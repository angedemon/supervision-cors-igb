#!/usr/bin/env python3
"""
Collecteur de supervision des stations CORS IGB.

À lancer sur un poste du LAN siège (192.168.180.0/24), qui voit les sites via les VPN.
Il écrit donnees/etat.json, que le tableau de bord (index.html) relit chaque minute.

Usage :
    python3 collecteur.py                 # boucle toutes les 60 s + serveur web sur le port 8080
    python3 collecteur.py --une-fois      # une seule collecte (pour cron / test)
    python3 collecteur.py --port 9000 --intervalle 120

Ce qui est mesuré :
  * Disponibilité / latence / pertes : ping de la passerelle du site (tous les routeurs).
  * Data mobile, signal, opérateur, alimentation : API web des RUT956 (RutOS 7),
    seulement si les variables d'environnement IGB_RUT_USER et IGB_RUT_PASS sont définies
    (créez un utilisateur en lecture seule sur les routeurs ; ne mettez jamais le mot de
    passe dans ce fichier).
  * Saisie manuelle : donnees/saisie_manuelle.json (solde data relevé par USSD, conso,
    tension batterie…), pour les routeurs Digi ou quand l'API ne donne pas l'info.

Uniquement la bibliothèque standard Python 3.8+.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import functools
import http.server
import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.request

ICI = os.path.dirname(os.path.abspath(__file__))
DONNEES = os.path.join(ICI, "donnees")
BRUT = os.path.join(DONNEES, "brut")
HISTO = os.path.join(DONNEES, "historique.jsonl")
ETAT = os.path.join(DONNEES, "etat.json")
MANUEL = os.path.join(DONNEES, "saisie_manuelle.json")

# Points d'accès de l'API RutOS 7 interrogés. À VALIDER sur un routeur (ex. KAYA) :
# les réponses brutes sont enregistrées dans donnees/brut/ pour vérifier les champs.
RUT_ENDPOINTS = {
    "modem": "/api/modems/status",
    "data": "/api/data_usage/status",
    "io": "/api/io/status",
    "systeme": "/api/system/device/status",
}

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE  # certificats auto-signés des routeurs


def maintenant():
    return dt.datetime.now(dt.timezone.utc)


def lire_json(chemin, defaut):
    try:
        with open(chemin, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return defaut


def ecrire_json(chemin, obj):
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, chemin)


# ---------------------------------------------------------------- ping
def ping(ip, n=3, delai=2):
    try:
        out = subprocess.run(
            ["ping", "-n", "-c", str(n), "-W", str(delai), ip],
            capture_output=True, text=True, timeout=n * delai + 5,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {"en_ligne": False, "latence_ms": None, "perte_pct": 100}
    m_perte = re.search(r"(\d+(?:\.\d+)?)% packet loss", out)
    m_rtt = re.search(r"= [\d.]+/([\d.]+)/", out)
    perte = float(m_perte.group(1)) if m_perte else 100.0
    return {
        "en_ligne": perte < 100,
        "latence_ms": round(float(m_rtt.group(1))) if m_rtt else None,
        "perte_pct": perte,
    }


# ---------------------------------------------------------------- API RUT956
def _requete(url, donnees=None, jeton=None, timeout=8):
    entetes = {"Content-Type": "application/json"}
    if jeton:
        entetes["Authorization"] = "Bearer " + jeton
    corps = json.dumps(donnees).encode() if donnees is not None else None
    req = urllib.request.Request(url, data=corps, headers=entetes)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _cherche(obj, *cles):
    """Cherche récursivement la première valeur dont la clé correspond (insensible à la casse)."""
    cles = [c.lower() for c in cles]
    pile = [obj]
    while pile:
        o = pile.pop(0)
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() in cles and v not in (None, "", "N/A"):
                    return v
            pile.extend(o.values())
        elif isinstance(o, list):
            pile.extend(o)
    return None


def _nombre(v):
    try:
        return float(str(v).replace(",", ".").split()[0])
    except (TypeError, ValueError, IndexError):
        return None


def interroger_rut956(site):
    user, mdp = os.environ.get("IGB_RUT_USER"), os.environ.get("IGB_RUT_PASS")
    if not (user and mdp):
        return {}
    base = "https://" + site["ip"]
    res = {}
    try:
        login = _requete(base + "/api/login", {"username": user, "password": mdp})
        jeton = _cherche(login, "token")
        if not jeton:
            return {"erreur_api": "connexion refusée"}
        brut = {}
        for nom, chemin in RUT_ENDPOINTS.items():
            try:
                brut[nom] = _requete(base + chemin, jeton=jeton)
            except Exception as e:  # point d'accès absent sur ce firmware
                brut[nom] = {"erreur": str(e)}
        os.makedirs(BRUT, exist_ok=True)
        ecrire_json(os.path.join(BRUT, site["code"] + ".json"), brut)

        m = brut.get("modem", {})
        res["signal_dbm"] = _nombre(_cherche(m, "rssi", "signal"))
        res["operateur"] = _cherche(m, "operator", "oper")
        res["techno"] = _cherche(m, "conntype", "net_mode", "ntype")

        d = brut.get("data", {})
        rx = _nombre(_cherche(d, "rx", "received", "rx_bytes"))
        tx = _nombre(_cherche(d, "tx", "sent", "tx_bytes"))
        if rx is not None or tx is not None:
            res["data_mois_go"] = round(((rx or 0) + (tx or 0)) / 1e9, 2)

        io = brut.get("io", {})
        adc = _nombre(_cherche(io, "adc0", "analog", "acl0"))
        if adc is not None:
            res["batterie_v"] = round(adc, 2)  # tension câblée sur l'entrée analogique
        din = _cherche(io, "din1")
        if din is not None:
            res["secteur"] = str(_cherche(din, "value", "state") if isinstance(din, dict) else din) in ("1", "high", "true", "True")

        s = brut.get("systeme", {})
        up = _nombre(_cherche(s, "uptime"))
        if up is not None:
            res["uptime_s"] = int(up)
        res["source_api"] = True
    except Exception as e:
        res["erreur_api"] = str(e)[:120]
    return res


# ---------------------------------------------------------------- historique
def ajouter_historique(t, mesures):
    ligne = {"t": int(t.timestamp()), "s": {c: [int(m["en_ligne"]), m["latence_ms"]] for c, m in mesures.items()}}
    with open(HISTO, "a", encoding="utf-8") as f:
        f.write(json.dumps(ligne) + "\n")


def charger_historique(jours=31):
    limite = time.time() - jours * 86400
    lignes = []
    try:
        with open(HISTO, encoding="utf-8") as f:
            for l in f:
                try:
                    o = json.loads(l)
                except ValueError:
                    continue
                if o["t"] >= limite:
                    lignes.append(o)
    except OSError:
        pass
    return lignes


def elaguer_historique(lignes):
    tmp = HISTO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for o in lignes:
            f.write(json.dumps(o) + "\n")
    os.replace(tmp, HISTO)


def stats_dispo(lignes, code, t_now):
    """Disponibilité 24 h / 7 j / 30 j et 48 tranches de 30 min pour les dernières 24 h."""
    now = t_now.timestamp()
    fenetres = {"dispo_24h": 86400, "dispo_7j": 7 * 86400, "dispo_30j": 30 * 86400}
    cumul = {k: [0, 0] for k in fenetres}
    tr = [[0, 0] for _ in range(48)]
    lat, derniere = [], None
    for o in lignes:  # un seul passage sur l'historique
        m = o["s"].get(code)
        if not m:
            continue
        age = now - o["t"]
        for k, f in fenetres.items():
            if age <= f:
                cumul[k][0] += m[0]
                cumul[k][1] += 1
        if age < 86400:
            i = 47 - int(age // 1800)
            tr[i][0] += m[0]
            tr[i][1] += 1
            if m[1]:
                lat.append(m[1])
        if m[0]:
            derniere = o["t"]
    res = {k: (round(100 * a / n, 1) if n else None) for k, (a, n) in cumul.items()}
    return {
        **res,
        "tranches_24h": [round(100 * a / n) if n else None for a, n in tr],
        "latence_moy_24h": round(sum(lat) / len(lat)) if lat else None,
        "derniere_vue": dt.datetime.fromtimestamp(derniere, dt.timezone.utc).isoformat() if derniere else None,
    }


# ---------------------------------------------------------------- collecte
_dernier_elagage = 0.0


def collecter(conf):
    sites = [s for s in conf["sites"] if s.get("actif", True)]
    t = maintenant()
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        pings = dict(zip([s["code"] for s in sites], ex.map(lambda s: ping(s["ip"]), sites)))
        apis = dict(zip(
            [s["code"] for s in sites],
            ex.map(lambda s: interroger_rut956(s) if s["routeur"] == "RUT956" and pings[s["code"]]["en_ligne"] else {}, sites),
        ))
    os.makedirs(DONNEES, exist_ok=True)
    ajouter_historique(t, pings)
    lignes = charger_historique()
    global _dernier_elagage
    if time.time() - _dernier_elagage > 3600:  # retire les mesures de plus de 31 jours
        elaguer_historique(lignes)
        _dernier_elagage = time.time()
    manuel = lire_json(MANUEL, {})

    sortie = []
    for s in conf["sites"]:
        e = dict(s)
        e.pop("_aide", None)
        if not s.get("actif", True):
            sortie.append(e)
            continue
        e.update(pings[s["code"]])
        e.update(stats_dispo(lignes, s["code"], t))
        sources = {"disponibilite": "ping"}
        api = apis.get(s["code"], {})
        for k, v in api.items():
            if v is not None:
                e[k] = v
                if k not in ("source_api", "erreur_api"):
                    sources[k] = "API RUT956"
        for k, v in manuel.get(s["code"], {}).items():
            if k.startswith("_"):
                continue
            if e.get(k) is None:
                e[k] = v
                sources[k] = "saisie manuelle"
        if e.get("data_restante_go") is None and e.get("data_mois_go") is not None and s.get("forfait_go"):
            e["data_restante_go"] = round(max(0, s["forfait_go"] - e["data_mois_go"]), 2)
            sources["data_restante_go"] = "calcul (forfait − conso)"
        e["sources"] = sources
        sortie.append(e)

    ecrire_json(ETAT, {
        "genere_le": t.isoformat(),
        "seuils": conf.get("seuils", {}),
        "api_rut956": bool(os.environ.get("IGB_RUT_USER")),
        "sites": sortie,
    })
    en_ligne = sum(1 for e in sortie if e.get("en_ligne"))
    print(f"[{t.astimezone():%H:%M:%S}] {en_ligne}/{len(sites)} sites en ligne", flush=True)


def servir(port):
    gestionnaire = functools.partial(http.server.SimpleHTTPRequestHandler, directory=ICI)
    gestionnaire.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), gestionnaire)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Tableau de bord : http://localhost:{port}/", flush=True)


def main():
    p = argparse.ArgumentParser(description="Collecteur de supervision CORS IGB")
    p.add_argument("--une-fois", action="store_true", help="une seule collecte, sans serveur web")
    p.add_argument("--intervalle", type=int, default=60, help="secondes entre deux collectes")
    p.add_argument("--port", type=int, default=8080, help="port du serveur web (0 = pas de serveur)")
    a = p.parse_args()
    conf = lire_json(os.path.join(ICI, "sites.json"), None)
    if not conf:
        raise SystemExit("sites.json introuvable ou invalide")
    if a.une_fois:
        collecter(conf)
        return
    if a.port:
        servir(a.port)
    while True:
        debut = time.time()
        try:
            collecter(lire_json(os.path.join(ICI, "sites.json"), conf))
        except Exception as e:
            print("Erreur de collecte :", e, flush=True)
        time.sleep(max(5, a.intervalle - (time.time() - debut)))


if __name__ == "__main__":
    main()
