# Bivouac

Simulation ASCII procédurale en terminal (TrueColor ou monochrome) avec cycle lumineux, météo dynamique, feu persistant et ambiance sonore optionnelle sous Windows.

![Aperçu de Bivouac](exemple.png)

## Aperçu

* **Reliefs et profondeur** : montagnes générées via `opensimplex` (repli sinusoïdal intégré), sapins, brume rasante et reflets sur le lac.
* **Cycle vivant** : transition crépuscule / nuit / aube, étoiles filantes, lucioles par temps doux et accumulation de neige en hiver.
* **Persistance** : l'état du camp (feu, météo, graine, cycle et pause) est sauvegardé dans `bivouac_state.json`.
* **Audio procédural** : crépitement du feu, pluie et vent synthétisés à la volée sous Windows (désactivé par défaut).

## Lancement

### Avec Python

```powershell
python bivouac.py

```

Avec l'ambiance sonore (Windows uniquement) :

```powershell
python bivouac.py --sound

```

*Dépendance optionnelle :* `pip install opensimplex` (pour un relief plus naturel ; un repli sinusoïdal est intégré si absente).

### Sans Python (exécutable Windows)

Un binaire autonome `bivouac.exe` peut être récupéré dans l'onglet **Releases** du dépôt.

## Options

| Option | Effet |
| --- | --- |
| `--mono` | Mode noir et blanc pur (détourage subtil des sapins et de la tente) |
| `--winter` | Force l'hiver (température négative, neige au lieu de la pluie) |
| `--sound` | Active l'ambiance sonore procédurale (Windows) |
| `--fps N` | Vitesse d'animation en images par seconde (1 à 30, défaut : `11`) |
| `--seed N` | Charge un paysage précis |
| `--reset` | Supprime l'état sauvegardé et génère un nouveau bivouac |

## Contrôles

| Touche | Action |
| --- | --- |
| `Espace` | Ajouter du bois au feu |
| `t` | Changer la phase du cycle lumineux |
| `p` | Mettre en pause / reprendre le cycle |
| `w` | Changer la météo |
| `m` | Activer / couper le son (Windows) |
| `r` | Générer une nouvelle graine (nouveau paysage) |
| `s` | Capturer la scène en fichier `.txt` |