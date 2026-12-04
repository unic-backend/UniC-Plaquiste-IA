# Recettes vidéo (atelier de montage de Claude)

Ce que Claude a appris le 04/11/2026 à partir des vidéos et des dépôts donnés par le patron, testé sur une machine **sans carte graphique**
(4 processeurs, 15 Go). Complète `docs/VIDEO.md` (Studio vidéo de l'appli) : ici, ce sont les outils et modèles de l'atelier, utilisés par Claude.
Rien n'est publié : les vidéos sont livrées au patron, qui décide.

## Modèles prêts (`scripts/video/modeles/`)
Rendu : `bash scripts/video/modeles/preparer.sh <modèle> [sortie.mp4]` (1080×1920, 30 i/s ; télécharge une fois les outils dans `~/.cache/unic-video`).

| Modèle | Style (vidéo de référence) | Durée | Contenu |
|---|---|---|---|
| `cloison` | vue éclatée 3D (« breakdown », V2) | 9 s | Cloison 72/48 : rails 48, montants tous les 60 cm, laine 45 mm, BA13 12,5 mm, bandes + enduit, légendes reliées |
| `plafond` | scène 3D décorative (V4) | 9 s | Salon le soir : la LED de la gorge fait le tour, puis les spots s'allument |
| `devis` | explication animée en cartes (V1) | 16 s | « Votre devis en 3 étapes » : WhatsApp, visite et métré à Dakar, devis gratuit sous 48 h, 8 ans / 180+ / 98 % |
| `references` | vitrine de chantiers | 16 s | Stade Abdoulaye Wade, Dakar Arena, UAM, Centre équestre (photos du site), signature avec le numéro |
| `etapes` | trait minimaliste (« /minimalistic-graphics », V2) | 10 s | Barres au trait : tracé, ossature, plaques, joints, peinture ; un point d'or monte de l'une à l'autre |
| `points` | grille de points (V2) | 11 s | 180 points = 180+ chantiers livrés ; le compteur compte les points allumés ; les 4 grands projets en or |
| `bonhomme` | histoire en bonhomme bâton (« /stick-figure », V2) | 12 s | Pièce nue → message à UniC (« devis gratuit sous 48 h ») → le plaquiste arrive → la plaque devient un faux plafond LED |
| `trajet` | trajet sur carte (« /map-route », V2) | 11 s | Dakar → Diamniadio sur la vraie côte (Natural Earth, domaine public), 28 km à vol d'oiseau, les 4 grands projets |
| `etsi` | 3D cartoon « et si ? » (V2) | 10 s | Maquette de salon (contours noirs, 3 tons) ; la caméra entre, les caissons jaillissent du plafond, la LED puis les spots s'allument |
| `enquete` | documentaire collage (façon Vox, référence du 13/11/2026) | 23 s | « 4 sites, un seul plaquiste » : papier quadrillé, photos des 4 sites JOJ Dakar 2026 en noir et blanc tramé à bord déchiré, bandeaux noirs, serif italique rouge, surligneur jaune, cercle et flèche bleus à la main, fil pointillé que la caméra suit d'un site à l'autre, 8 ans / 180+ / 98 %, carte de fin sombre |
| `produit` | pub de produit (« motion ad » d'application, référence du 13/11/2026) | 18 s | Fond clair et sol de points en perspective ; téléphone dont l'écran est construit en code ; un doigt appuie, les 4 services sortent de l'écran en cartes ; message tapé lettre par lettre ; le bleu de la marque inonde l'image jusqu'à la carte de fin |
| `lions` | documentaire sportif, **hors UniC** (règle : tous les sujets) | 24 s | « Le parcours des Lions » : terrain tracé au trait, tableaux d'affichage, compteur, un ballon passe d'une date à l'autre, fin sur le drapeau. Faits vérifiés (FIFA, CAF) ; un fait contesté est laissé de côté ; aucune photo de joueur (droits) |

Chiffres et coordonnées = ceux de `FACTS` / `FACT_STATS` (`backend/app/video_studio.py`) ; photos = dossier `images/` du site.

**Créer un modèle** : une page HTML 1080×1920 avec un élément racine `data-composition-id="main" data-duration="…"`, une timeline GSAP en pause
enregistrée dans `window.__timelines["main"]`, et pour la 3D un `renderAt(t)` appelé par l'évènement `hf-seek` (`e.detail.time`).
Tout doit dépendre du temps `t` seulement (pas d'horloge, pas de hasard non fixé) : HyperFrames filme les images dans le désordre.
Bibliothèques et polices en local (`lib/`, `fonts/`, copiées par `preparer.sh`), jamais depuis un CDN.
Un trait qui se dessine : `pathLength="1" stroke-dasharray="1" stroke-dashoffset="1"`, animé par `attr: { "stroke-dashoffset": 0 }`
(animé en style, GSAP arrondit les px et le trait apparaît d'un coup). Un compteur suit le même temps que ce qu'il compte (`onUpdate`).
Vérifier avant de rendre : `UNIC_VIDEO_IMAGES="1.2,4.5,9" bash scripts/video/modeles/preparer.sh <modèle> dossier` écrit ces images arrêtées (et une planche) sans filmer : les regarder.
`backend/tests/test_video_modeles.py` refuse un modèle qui charge quelque chose depuis Internet ou qui dépend de l'horloge ou du hasard.

## Recettes testées
| Besoin | Outil (licence) | Commande / point clé |
|---|---|---|
| Sous-titres mot à mot, mot dit en jaune | faster-whisper (MIT) + `scripts/video/captions.py` | modèle `small`, `language="fr"`, `word_timestamps=True` → `mots.json` → `python scripts/video/captions.py mots.json st.ass 1080 1920` → `ffmpeg -i v.mp4 -vf ass=st.ass` |
| Effets sur une vidéo face caméra (texte derrière la tête, graphique en verre, liste cochée…) | claude-video-effects (MIT, 51 effets) | `scripts/setup.sh` puis `fx.py --plan plan.json video.mp4 sortie.mp4` ; besoin de `libegl1` ; une vidéo du patron filmée de face |
| Couper sur le rythme de la musique | librosa (ISC) | `librosa.beat.beat_track` → temps forts |
| Trouver les plans d'une vidéo | PySceneDetect (BSD) | `detect(video, ContentDetector())` |
| Détourer une personne sans fond vert | rembg (MIT) | modèle `u2net_human_seg` |
| Couper les silences | auto-editor (Unlicense) | `--edit audio:threshold=0.04 --margin 0.15sec` |
| Étudier une référence image par image | `scripts/video/etudier.py` (ffmpeg) | `python scripts/video/etudier.py ref.mp4 dossier` → une image tous les quarts de seconde, en planches ; les regarder TOUTES avant d'écrire le brief. Sert aussi à relire son propre rendu (`… 2` = 2 images/s) |
| Vidéos de référence | yt-dlp (Unlicense) | `--js-runtimes node` ; une vidéo de tiers sert à étudier, jamais à republier |
| Stabiliser, ralentir, niveau sonore | FFmpeg (déjà là) | filtres `vidstabdetect/vidstabtransform`, `minterpolate`, `loudnorm` |
| Voix off en français, sans carte graphique ni compte | Kokoro-82M (Apache-2.0) via `hyperframes tts` (Apache-2.0) | `HYPERFRAMES_PYTHON=/opt/atelier-video/bin/python npx hyperframes tts "texte" -v ff_siwis -s 0.95 -o voix.wav` (≈ 9 s de voix en quelques secondes). Écrire « Unik Plaquiste » (sinon « unissé ») et le numéro en lettres (« soixante-dix-sept, sept cent huit… »). Contrôle : retranscrire avec faster-whisper avant de monter. |
| Croquis expliqué, étape par étape | Sketchy (MIT), copie dans `frontend/public/vendor/sketchy` | `node scripts/croquis.mjs scene.txt dossier/` → `etape-N.png` (l'élément dont parle la voix entouré en rouge) ; mode d'emploi `docs/skills/unic-croquis/SKILL.md` |

## Maîtrise universelle (règle du patron : tous les domaines, pas seulement le placo)
Chaque style se choisit d'après ce qu'il faut MONTRER, jamais d'après le métier. Même outil, autre domaine :

**Kit Video Studio (15/11/2026, 52 styles, tous sujets)** : `bash scripts/video/studio-kit.sh` installe hors du dépôt
(`~/.cache/video-studio-kit`, commit figé). Avant d'écrire, lire le mode d'emploi du style : `~/.cache/video-studio-kit/.claude/skills/<style>/SKILL.md`.
Prêts dans une session Claude Code : `sci-flat` (schéma de manuel), `sci-fluoro`, `sci-molecular`, `sci-notebook`, `exploded-product` (vue éclatée 3D),
rendus par `node ~/.cache/video-studio-kit/video-studio/tools/page-render.mjs <dossier> --out clip.mp4 [--size 1080x1920]`
(testé : « La science du feu » en français, 5 s, 1920×1080). Autres styles (tvhead, what-if, pâte à modeler, Remotion, Blender, 66 films lemo) :
`node setup.mjs` dans le kit (télécharge navigateurs et modèles). Licences : MIT pour la plupart ; sans licence (remotion-*, claude-animation-styles,
code propre au kit) → usage personnel, jamais recopié dans ce dépôt.

| Domaine | Montrer | Outil (Studio de l'appli / atelier) |
|---|---|---|
| Trading, commerce, ventes | une évolution, un écart | `chart` (courbe + %), `counter`, `stats` |
| Agriculture | ce dont un sol ou une plante est fait ; une saison | `layers3d` (horizons du sol), `bars` (semis → récolte), `chart` (rendement) |
| Élevage, pêche | un effectif ; un cycle de vie ; une zone | `dots` (un point par bête), `bars` (œuf → adulte), `route` (sortie en mer) |
| Informatique, technologie | du code, une architecture | `code` (éditeur qui se tape), `layers3d` (couches d'une application), `flow` |
| Logistique, export | un trajet, des étapes | `route`, `flow`, `counter` (délais) |
| Sport | une équipe, un score, une progression | `dots` (joueurs), `chart` (buts, temps), `stats` |
| Intérieur, déco, BTP | un ouvrage, une ambiance | `layers3d`, `room3d`, modèles `cloison` et `plafond` |

Vérité partout : un chiffre vient de la demande ou d'une source sûre ; s'il illustre seulement, le mot « exemple » est écrit à l'écran.

## Règles de qualité retenues
- **Vrai** : jamais d'avis, de chiffre, de chantier ou de garantie inventés ; un exemple est marqué « exemple ».
- **Compréhensible sans le son** : à la fin, on sait ce que fait UniC et quoi faire (devis, WhatsApp).
- **Juger chaque rendu** sur des images arrêtées avant de livrer : texte qui touche le titre, flèche qui vise la mauvaise pièce, contraste (blanc sur jaune illisible), accents coupés, virgule décimale française.
- **Mise en scène** : un sujet qui remplit 60 à 85 % du cadre ; une idée par plan ; 3D seulement quand elle explique (vue éclatée, lumière) ; légendes rangées en colonne sans traits qui se croisent.
- **Lumière 3D** sans carte graphique : panneaux lumineux (`RectAreaLight`) pour une gorge LED, lumière qui rebondit (hémisphère chaude) sinon le plafond reste noir.

## Méthode « comme la référence » (apprise le 13/11/2026 : trois vidéos faites avec Claude, et le skill cinetic, MIT)
1. **Étudier, pas survoler** : `etudier.py` sur la référence, toutes les planches regardées ; noter le fond, les polices, les couleurs (3 au plus), ce qui bouge, comment une scène passe à la suivante, la durée de chaque plan.
2. **Un brief, puis une fabrication neuve** : les idées en vrac du patron deviennent UN brief écrit (sujet, format, durée, style, faits vrais, interdits) ; la fabrication part de ce brief, pas du fil de la discussion. Une idée nouvelle en cours de route s'ajoute au brief, elle ne fait pas tout refaire.
3. **Corriger par liste numérotée** : après chaque rendu, les défauts sont écrits « 1. … 2. … » ; on change seulement ce qui est sur la liste, on laisse tout le reste. Le Studio de l'appli fait pareil (« Corriger le scénario »).
4. **Règles de film** (cinetic) : ce que c'est se comprend en 3 s ; lignes de 2 à 7 mots, mots d'un client, jamais de formule creuse ; l'image prouve la ligne sans la répéter ; un élément passe d'une scène à l'autre (le fil pointillé, le téléphone, la marque) ; une coupe se cache dans un flou ou un mouvement, jamais de fondu enchaîné de deux scènes ; un seul fond, changé une fois au plus (la carte de fin) ; rien d'immobile plus d'une seconde (zoom lent, sol qui avance) ; la carte de fin continue d'avancer jusqu'à la dernière image.
5. **Juger sur images** : `UNIC_VIDEO_IMAGES=…` avant de filmer, `etudier.py sortie.mp4 dossier 2` après.

Vaut pour toute vidéo, d'UniC ou personnelle (anniversaire, famille, sport, autre métier) : seuls les faits et les médias changent, ils viennent du patron.

## Vidéo « UGC » avec l'IA (apprise le 04/12/2026 : kit gratuit de @Heatscales, heatugckit.pages.dev, page promotionnelle)

But : une vidéo verticale courte, façon « une personne parle à son téléphone ». Les étapes, dans l'ordre :
1. **Personnage** : générer 4 images (Google AI Studio, Leonardo ou Bing Image Creator), en garder UNE, et la réutiliser comme
   référence pour toutes les vidéos : le visage ne change plus. Prompt type : selfie spontané, 9:16, lumière de fenêtre, peau
   réaliste, « Not studio, not glossy. »
2. **Script** (Claude) : 20 s maximum, 55 mots maximum. Structure : accroche de 2 s, problème, essai, résultat, appel doux.
   Ton parlé, et 3 accroches au choix.
3. **Voix** : synthèse vocale (ElevenLabs gratuit, CapCut ou voix du téléphone), vitesse 1,0 à 1,05, « comme à un ami »,
   jamais une voix d'annonceur. Export en MP3.
4. **Animation et lèvres** : image vers vidéo (Kling, Hailuo, Pika, crédits gratuits du jour), clips de 5 à 10 s, synchronisés
   sur le MP3. Prompt : la personne parle à la caméra, petits mouvements de tête, clignements, léger tremblement du téléphone,
   un seul plan, sans coupe, visage identique à la référence.
5. **Montage** (CapCut) : couper les silences de plus de 0,5 s, 2 ou 3 gros plans du sujet, musique vers 10 %, sous-titres,
   export 1080 × 1920.

Économiser les crédits : même image de référence partout, clips courts assemblés au montage, 2 ou 3 outils en rotation,
générations groupées le jour où les crédits reviennent. Les offres « gratuites » changent souvent : vérifier avant.

**Règles UniC** (elles passent avant la recette) :
- Toujours signaler le contenu IA (étiquette TikTok, Instagram, YouTube, X).
- Jamais de faux client ni de faux avis : un personnage IA ne se présente pas comme un client satisfait. Les avis restent de
  vrais avis Google.
- Pour UniC, ce format sert à expliquer (conseils, avant/après réels, offre), avec une voix qui dit qui parle.
- Aucune affirmation non vérifiée (prix, délais, garanties).

## Écartés (et pourquoi)
- Usage commercial interdit : video-talkcraft, anything2explainer (PolyForm Noncommercial), video-editor-skills (DaVinci payant, non commercial).
- Remotion : licence payante au-delà de 3 personnes dans l'entreprise. OpenMontage (AGPL) : lu pour apprendre, aucun code repris.
- Carte graphique nécessaire : ComfyUI, FreeVideo, Real-ESRGAN, RIFE. Applications à écran : Audacity, Subtitle Edit, OpenToonz, Penpot, cables.gl.
- Voix off (Chatterbox, Qwen3-TTS) : très lent sans carte graphique ; Kokoro (ci-dessus) suffit.
- HyperFrames `reverse-any-video` (refaire une vidéo plan par plan) : fonction payante « Pro » de HeyGen, avec télémétrie et rendu dans leur nuage : non.
- Catalogue HeyGen (10 000 musiques, bruitages, 75 000 images) : compte HeyGen gratuit nécessaire, droits d'usage commercial à vérifier : décision du patron.
- cinetic lui-même (13/11/2026) : son moteur par défaut est Remotion (licence payante, voir plus haut) et ses contrôles demandent scipy, opencv, librosa et une musique sous licence à chaque film ; ses RÈGLES sont reprises ci-dessus, aucun code copié.
- Liste « 12 skills, one film crew » (09/11/2026) : ElevenLabs (clé payante ; Kokoro suffit), musique IA type Suno (droits commerciaux incertains), ComfyUI, WebGPU, shaders (carte graphique ou pages web lourdes) : non. Storyboards « réalisateur » : notre `spec.json` découpe déjà en plans.

## Garder l'atelier d'une session à l'autre
La machine de Claude est effacée entre deux sessions. Script à coller une fois par le patron dans les réglages de l'environnement
(menu de l'environnement › Modifier › Script d'installation) :
```bash
apt-get install -y -q --no-install-recommends libegl1 libgles2 libgl1 || true
python3 -m venv /opt/atelier-video
/opt/atelier-video/bin/pip install -q faster-whisper==1.2.1 librosa==0.11.0 scenedetect==0.7.2 auto-editor==29.3.1 \
  "rembg[cpu]==2.0.69" color-matcher==0.6.0 yt-dlp==2026.10.26 pillow==10.4.0 kokoro-onnx==0.6.1 soundfile==0.14.0
npm install --prefix "$HOME/.cache/unic-video" --no-save --silent hyperframes@0.9.26 three@0.187.0 gsap@3.15.1 \
  @fontsource/anton@5.3.0 @fontsource/inter@5.3.0 @fontsource/instrument-serif@5.2.8
git clone -q --depth 1 https://github.com/Vibha-Ramprakash/claude-video-effects /opt/atelier-video/effects \
  && bash /opt/atelier-video/effects/scripts/setup.sh
```
HyperFrames : toujours `HYPERFRAMES_NO_TELEMETRY=1 DO_NOT_TRACK=1` (statistiques coupées) et jamais `hyperframes publish`.

## Pas encore
Ces modèles dans le Studio de l'appli (il faudrait installer HyperFrames dans `.github/workflows/video.yml`, zone protégée : décision du patron) ;
Blender ; une vraie vidéo du patron face caméra pour les effets.
