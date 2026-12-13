# flp2ardour : projet FL Studio 21 → session Ardour (greffons libres)

Convertit la structure d'un projet FL Studio 21 (`.flp`, ou `.zip` exporté par FL) en session
Ardour, en remplaçant les effets natifs de FL par des greffons libres. Python 3.9+, sans
dépendance ; fonctionne sous Windows et Linux (macOS non essayé).

Licence : GPL 3 ou ultérieure (`LICENSE`). Projet indépendant, sans lien avec Image-Line ;
FL Studio et Fruity sont des marques d'Image-Line. Le format FLP, non documenté, est lu
d'après les descriptions de PyFLP (GPL 3) et de FLPKit, pour l'interopérabilité.

## Prérequis

- **Ardour 8 ou plus**, avec son interpréteur `ardourN-lua` (`ardour8-lua.exe` dans
  `C:\Program Files\Ardour8\bin` sous Windows ; trouvé seul, sinon `--ardour-lua`).
- **ffmpeg** facultatif (MP3, FLAC, OGG… ; sans lui : WAV seulement, rééchantillonnage linéaire).
- Les greffons libres conseillés : le rapport dit lesquels manquent et où les prendre (pages des
  projets, jamais `apt`) ; voir « Greffons ».

## Utilisation

```
python flp2ardour.py MonProjet.flp -o D:\Sessions\MonProjet --samples D:\Samples
python flp2ardour.py MonProjet.zip -o ~/Sessions/MonProjet          (zip : samples dedans)
python flp2ardour.py MonProjet.flp --dry-run                         (rapport seul)
python flp2ardour.py --list-plugins                                  (greffons vus par Ardour)
```

- `--samples DOSSIER` (répétable) : où chercher les samples dont le chemin d'origine n'existe
  pas (recherche par nom de fichier). Le plus sûr : **File > Export > Project data files** dans FL
  (zip avec les samples).
- `--fl-data VAR=DOSSIER` : valeur d'une variable de chemin de FL (`%FLStudioFactoryData%`…),
  trouvée seule si FL est installé sur la machine.
- `--plugin-path DOSSIER` (répétable) : dossier de greffons VST3 ou LV2 hors des dossiers
  d'Ardour (par exemple Vital installé dans un dossier à part). Pour la conversion seulement :
  le script travaille sur une copie temporaire de la configuration et du cache d'Ardour (les
  VST3 du dossier y sont analysés par le scanner d'Ardour) ; la configuration d'Ardour n'est
  pas modifiée. Pour entendre ces greffons en ouvrant la session, ajouter le dossier dans
  Ardour (Préférences > Greffons) et relancer la recherche des greffons.
- `--arrangement N`, `--rate 48000`, `--ffmpeg`, `--no-recent`, `--no-home-search`.

Le rapport (`flp2ardour_rapport.txt` dans la session, et à l'écran) liste : les greffons du
projet installés mais hors des dossiers d'Ardour (cherchés dans le dossier personnel, avec le
dossier à donner à `--plugin-path`), les greffons libres à installer (avec l'adresse du projet), ce qui n'est pas converti, les avertissements. Après
l'installation d'un greffon, relancer la conversion dans un nouveau dossier. Code de retour 3 si
la relecture de la session par Ardour ne trouve pas ce qui a été écrit.

## Ce qui est converti

| FL Studio | Ardour |
|---|---|
| Tempo (constant), mesures, marqueurs | carte de tempo, changements de mesure, repères |
| Canal Sampler / clip audio | piste audio ; une région par note (hauteur par rééchantillonnage, vélocité en gain) ou par clip (décalage et longueur) |
| Canal générateur (synthé) | piste MIDI, une région par clip de pattern (règles de lecture de FL : coupe, rognage) |
| VST tiers (Fruity Wrapper) | même greffon s'il est installé ; réglages repris si le greffon est un VST3 dans FL et dans Ardour (état du greffon recopié, `vst_state.py`) ; VST2 : réglages non repris |
| Synthé natif de FL | piste MIDI avec ACE Reasonable Synth en attendant (garde le routage) |
| Layer | ses canaux enfants |
| Inserts du mixeur | bus (gain, pan, mute) ; routages à 0 dB en connexion, autres en envoi auxiliaire |
| Effets natifs | équivalent libre installé ; sinon greffon ACE d'attente, ou rien, et message |
| Clip muet, piste de playlist coupée | région muette |
| Clips d'automation | lignes d'automation d'Ardour en lecture (voir « Automation ») |
| Tempo automatisé | carte de tempo, un tempo par temps |
| Sample WAV en Ogg Vorbis (samples d'usine de FL) | décodé par ffmpeg |

Non converti (dit dans le rapport) : réglages des VST2 et des effets natifs, accord fin des notes, étirement du
sampler, glissés (slide), Patcher (contenu listé), envois de FL (Fruity Send), polarité/échange
L-R des inserts, effets d'un canal (Sampler : enveloppes, filtres), automation hors de la liste
ci-dessous.

## Automation

Clips d'automation de la playlist (positions, rognage, coupure par un clip suivant, valeur
gardée après la fin du clip ; courbes simple et double, maintien ; autres formes approchées) :

| Cible dans FL | Dans Ardour |
|---|---|
| Volume, panoramique d'un canal | gain, panoramique de la piste |
| Volume, panoramique d'un insert | gain, panoramique du bus |
| Niveau d'envoi entre inserts | gain de l'envoi auxiliaire (l'envoi est créé même à 0 dB) |
| Niveau d'envoi vers le Master | fader du bus si le Master est sa seule sortie (Ardour n'a pas d'envoi vers le master) |
| Volume général | trim du master |
| Tempo | carte de tempo : un tempo par temps, choisi pour que chaque temps tombe à l'heure de FL (Ardour 8 ne place un tempo que sur un temps entier) |
| Paramètre d'un VST tiers | même paramètre, si le même VST est trouvé en VST2/VST3 (numéro de FL repris ; valeur linéaire dans l'étendue du paramètre) |

Non convertis, listés : paramètres des effets natifs remplacés (autres paramètres), LFO des clips,
hauteur, modulation, délai d'un canal, volume d'un Layer, dosage d'un emplacement, automation
dans les patterns, clips sans cible, contrôleurs internes (Peak Controller, Formula…).

## Greffons

Table des équivalents : `plugin_map.py` (`FL_EFFECTS`, rôle → candidats dans l'ordre de
préférence, `PROJECTS` : pages et plateformes). La recherche se fait dans la liste d'Ardour
(LV2 > VST3 > Lua > VST). Si le préféré manque, le rapport donne le projet à installer **pour
la plateforme courante** (ex. sous Windows, Dragonfly ou ZAM plutôt que LSP et Calf, sans
version Windows) ; un greffon dont les fichiers sont présents mais qu'Ardour ne voit pas est
signalé (relancer un balayage des greffons dans Ardour).

## Limites connues

- Format FLP non documenté (lu d'après PyFLP et FLPKit). Visé : FL 21 ; FL 20 et 2024-2026
  lus aussi, moins sûrs. Essais : un vrai projet FL 21.2.2 (41 pistes, 199 clips
  d'automation), des projets FL 20 et 25, un projet FL 21 synthétique (`tests/`).
- Automation : rendu non écouté (Ardour sans interface ne fait pas de rendu) ; points et
  valeurs vérifiés dans la session.
- Volumes : loi de FL approchée (`fl_gain`) ; vérifier à l'oreille.
- Windows : non essayé sur une vraie machine.
- Réglages des VST3 : vérifiés sur Vital (six états différents relus et réenregistrés par
  Ardour), pas écoutés. Un VST3 sous Windows dans FL et sous Linux ici lit le même état si le
  greffon le permet (Vital oui). VST2 (ZynAddSubFX…) : format de FL non décodé.

## Tests

```
python -m unittest discover -s tests -v
```

Projet FL 21 synthétique écrit par `tests/flp_writer.py` ; le test de bout en bout demande
`ardourN-lua` (sauté sinon).

## Fichiers

`flp_reader.py` (lecture du FLP), `converter.py` (plan de la session), `vst_state.py` (réglages des VST3), `automation.py`
(courbes, clips, carte de tempo), `plugin_map.py`,
`plugin_search.py` (équivalents, messages d'installation), `session_builder.py` (Lua puis XML de
la session : régions, repères), `ardour_lua.py`, `audio_tools.py` (WAV, ffmpeg), `midi_file.py`,
`flp2ardour.py` (ligne de commande).
