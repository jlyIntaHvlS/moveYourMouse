# moveYourMouse 🖱️

[English](README.md) | [中文](README_zh.md) | **Français**

Un outil Windows léger et mono-fichier qui transforme vos tâches de souris répétitives en **cartes d'étapes** et les rejoue pour vous. Prend en charge les clics de souris, les clics par reconnaissance d'image, la saisie clavier et l'enregistrement complet de trajectoires — avec des délais par étape et une bibliothèque de flux SQLite intégrée.

## ✨ Fonctionnalités

- **Liste d'étapes en cartes** : chaque étape est une carte arrondie colorée — cliquez sur une carte pour l'éditer à droite, **faites-la glisser pour la réordonner** ; les étapes d'image affichent une vignette de leur modèle
- **Types d'étapes** : clic de souris (gauche / double / droit), déplacement, clic par image, saisie de texte (via presse-papiers, Unicode), touches (simples / combinées), attente
- **Clic par reconnaissance d'image** : capturez un bouton/icône à l'écran comme modèle et choisissez **exactement où cliquer dans le modèle** (centre par défaut) ; correspondance à l'écran avec confiance ≥ seuil (90 % par défaut), multi-échelle, tentatives multiples et conversion automatique des coordonnées DPI
- **Enregistrement de trajectoire** : cliquez sur **Enregistrer**, utilisez votre souris normalement, appuyez sur `Échap`. Vos déplacements et clics sont **découpés en segments à chaque clic** ; nommez chaque segment pour en faire des cartes indépendantes. La lecture reproduit votre rythme exact
- **Montage de trajectoire (chronologie)** : chaque étape de trajectoire dispose d'une chronologie façon montage vidéo — cliquez/glissez pour placer le curseur, **coupez avant/après le curseur**, **scindez une prise en deux étapes** et **restaurez la prise entière** à tout moment (l'enregistrement d'origine est conservé) ; vitesse de lecture par étape : 0,5× – 2×
- **Bibliothèque de flux SQLite** : nommez, enregistrez, chargez et supprimez des flux (`flows.db`) ; les anciens flux JSON sont migrés automatiquement
- **Délai par étape** : pause après chaque action pour suivre le rythme de chargement des pages
- **Raccourcis globaux** : `F9` démarrer, `F10` arrêter ; envoyez la souris dans le coin supérieur gauche pour un arrêt d'urgence
- **Lecture en boucle** : répétez le flux N fois ; une étape en échec peut être ignorée sans interrompre le flux
- **Diagnostic** : journal d'exécution complet (`run.log`) et captures annotées (`debug_last_match.png` : cadre rouge = correspondance, point vert = point de clic)

## 🚀 Démarrage rapide

### Option 1 — exécuter l'exe (recommandé)

1. Téléchargez `moveYourMouse.exe` et double-cliquez (Python non requis)
2. Le premier lancement s'auto-extrait en 3 à 5 s — c'est normal

### Option 2 — depuis les sources

```bash
pip install -r requirements.txt   # 即 pyautogui pynput pyperclip opencv-python pillow numpy
python moveYourMouse.py
```

Prérequis : Windows 10/11, Python 3.10+

## 📖 Utilisation

1. Choisissez un type d'étape dans l'éditeur de droite, remplissez les paramètres, cliquez sur **Ajouter** — une carte apparaît à gauche
2. **Clic par image** : cliquez sur **Capturer** et entourez le bouton/l'icône cible. Puis cliquez sur **Choisir le point de clic** et indiquez où cliquer dans le modèle (centre par défaut). Gardez des modèles petits et stables (le bouton lui-même, sans le fond changeant autour)
3. **Cliquez sur une carte** pour la charger dans l'éditeur, modifiez, puis **Mettre à jour l'étape sélectionnée** ; **glissez les cartes** pour les réordonner (les boutons flèche fonctionnent aussi)
4. **Enregistrement** : cliquez sur **Enregistrer** → utilisez la souris → appuyez sur `Échap`. Nommez chaque segment détecté dans la fenêtre puis ajoutez-les tous au flux. Une étape de trajectoire ne peut avoir que son délai modifié — réenregistrez pour changer le mouvement
5. Saisissez un **nom de flux** et cliquez sur **Enregistrer dans la base** ; choisissez-en un dans la liste déroulante pour **Charger** ou **Supprimer**
6. Cliquez sur **▶ Démarrer** (ou `F9`) — la lecture commence après un compte à rebours de 3 s ; réglez **Nombre de boucles** pour répéter

## ⚠️ Remarques

- **Fenêtres élevées** : les clics vers des applications exécutées en administrateur sont silencieusement bloqués par Windows — exécutez aussi cet outil en administrateur (clic droit sur l'exe → Exécuter en tant qu'administrateur)
- **Faux positifs antivirus** : l'exe mono-fichier embarque des bibliothèques d'automatisation d'entrées ; ajoutez une règle de confiance si signalé
- **Coordonnées fixes** : préférez le **clic par image** dès que l'interface bouge
- Écran principal uniquement ; les modèles reposent sur l'apparence de l'écran — recapturez après un changement de thème/résolution

## 🛠️ Compiler l'exe depuis les sources

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "moveYourMouse" \
  --hidden-import pynput.keyboard._win32 --hidden-import pynput.mouse._win32 \
  moveYourMouse.py
```

## 📁 Structure

```
moveYourMouse/
├── moveYourMouse.py    # sources (Python pur, exécutable directement)
├── moveYourMouse.exe   # build autonome, double-clic pour lancer
├── templates/          # modèles de clic par image (créés automatiquement)
├── examples/           # flux d'exemple (JSON, migrés vers SQLite au premier démarrage)
└── flows.db            # base de données de flux — stockée dans %APPDATA%\moveYourMouse
```

Générés à l'exécution : `run.log` (journal), `debug_last_match.png` (capture annotée), `flows.db` (base de flux) et `settings.json` (langue de l'interface) — tous conservés dans `%APPDATA%\moveYourMouse` pour survivre aux mises à jour.

## Licence

MIT
