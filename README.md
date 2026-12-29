# Supervision des stations CORS IGB

Tableau de bord local qui suit, pour chaque station :

- **Disponibilité** : en ligne ou hors ligne, latence, pertes, disponibilité sur 24 h, 7 j et 30 j, dernière réponse.
- **Data mobile** : consommation du mois, forfait, data restante, opérateur, signal 4G.
- **Électricité** : présence du secteur ou du solaire, tension de la batterie.
- **Alertes** : site injoignable, forfait presque épuisé, batterie faible, coupure secteur, latence élevée.

Les fichiers :

| Fichier | Rôle |
|---|---|
| `index.html` | le tableau de bord (s'actualise seul chaque minute) |
| `collecteur.py` | interroge les sites et écrit `donnees/etat.json` |
| `sites.json` | inventaire : nom, IP, routeur, **forfait en Go**, jour de renouvellement, seuils d'alerte |
| `donnees/saisie_manuelle.json` | valeurs relevées à la main (solde USSD, tension…) |
| `donnees/historique.jsonl` | historique des pings (31 jours), créé automatiquement |

Sans `donnees/etat.json`, la page affiche des **données de démonstration**, signalées par un bandeau jaune.

---

## 1. Installation (5 minutes)

Il faut un PC ou un serveur **du LAN siège (192.168.180.0/24)** allumé en permanence. Ce poste voit les sites à travers les VPN du FortiGate. Il lui faut Linux ou Windows avec Python 3.8 ou plus récent, sans autre paquet.

```bash
cd supervision
python3 collecteur.py
```

Ouvrir ensuite **http://localhost:8080/**, ou `http://<IP-du-poste>:8080/` depuis un autre PC du siège.

Pour un démarrage automatique sous Linux, créer un service systemd ou ajouter cette ligne à la crontab :

```bash
@reboot cd /chemin/vers/supervision && python3 collecteur.py >> donnees/collecteur.log 2>&1
```

À ce stade, **seule la disponibilité est mesurée** (par ping), pour toutes les stations.

---

## 2. Data et signal des RUT956 (10 sites)

Les RUT956 tournent sous RutOS 7, qui fournit une API web. Les étapes :

1. Sur chaque RUT956, créer un **utilisateur en lecture seule** (System → Administration → User settings), avec le même identifiant sur tous les sites.
2. Activer le compteur de data mobile (Services → Data limit / Mobile usage). Il est actif sur KAYA (`mdcollectd`).
3. Lancer le collecteur avec les identifiants en variables d'environnement. **Ne jamais les écrire dans un fichier.**

   ```bash
   IGB_RUT_USER=supervision IGB_RUT_PASS='…' python3 collecteur.py
   ```

4. **À valider sur un premier site (KAYA conseillé).** Les réponses brutes de l'API sont enregistrées dans `donnees/brut/KAYA.json`. Si la data, le signal ou la tension restent à « — », envoie ce fichier pour qu'on ajuste les noms de champs. Les chemins d'API interrogés sont listés en tête de `collecteur.py` (`RUT_ENDPOINTS`).

Le poste du siège doit pouvoir joindre `https://192.168.<site>.1` (port 443) à travers le VPN. Les règles `CENTRE_vers_<SITE>` du FortiGate autorisent déjà tous les services.

Autre option : les RUT956 sont déjà inscrits sur **Teltonika RMS** (`rms_mqtt` actif). Le portail RMS affiche aussi la data, le signal et le temps de fonctionnement. Son API pourrait remplacer l'interrogation directe si tu préfères.

---

## 3. Électricité

Aucun routeur ne mesure l'alimentation aujourd'hui : les entrées des RUT956 ne sont pas câblées. Pour l'obtenir :

| Mesure | Câblage sur le RUT956 | Affichage |
|---|---|---|
| Tension de la batterie | batterie 12 V → **entrée analogique** (vérifier la plage admise dans la fiche technique du RUT956) | « 12,6 V », alerte sous 11,8 V, critique sous 11,2 V |
| Présence secteur ou solaire | contact sec d'un relais alimenté par le secteur ou le régulateur → **entrée numérique DIN1** | « Secteur » ou « Batterie » |

Les seuils se règlent dans `sites.json` → `seuils`.

---

## 4. Data restante : comment l'obtenir

Le routeur mesure ce qu'il consomme, pas le solde chez l'opérateur. Le tableau de bord calcule donc **data restante = forfait − consommation du mois**. Pour que ce calcul soit juste :

- Renseigner dans `sites.json` le **`forfait_go`** réel de chaque SIM et le jour de **`renouvellement`**. Les valeurs actuelles (30 Go, le 1er du mois) sont provisoires.
- Si le solde réel est connu (code USSD de l'opérateur, SMS), le saisir dans `donnees/saisie_manuelle.json` (`data_restante_go`). Une étape suivante possible : lire automatiquement ce solde par USSD ou SMS depuis le RUT956.

---

## 5. Routeurs Digi (6 sites) et sites non identifiés

Les Digi TransPort (Manga, Dédougou, Gaoua, Fada, Ouahigouya, Koubri) sont supervisés par ping. Pour la data et l'alimentation, il y a deux options :

- la saisie manuelle dans `donnees/saisie_manuelle.json` ;
- l'activation de SNMP sur les Digi, à ajouter au collecteur (à faire).

Huit sites n'ont pas de sauvegarde de routeur dans `backup/Routeur/` : Dori, Bobo, Diapaga, BF01, Koudougou, TGDA, DPGO et Test. Leur type est marqué « inconnu » dans `sites.json`, à compléter. TGDA et DPGO sont marqués `"actif": false` en attendant confirmation.

---

## Remarque réseau

Le ping vers les sites **sur l'ancien hub GRE** (Dori, Diapaga, Koubri…) et vers les 11 sites touchés par le conflit de routes (voir l’analyse de la configuration FortiGate, point R1) peut échouer. Dans ce cas, c'est le routage qui est en cause, pas la station. Le tableau de bord sert justement à le repérer.
