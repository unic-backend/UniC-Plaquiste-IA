# ChatGPT, OpenAI et Claude dans UniC IA

Ce guide couvre deux connexions distinctes : utiliser UniC depuis ChatGPT via MCP, et choisir OpenAI comme moteur de la conversation dans UniC. La collaboration permet aux deux fournisseurs d'analyser le même dossier avant une seule exécution des outils métier.

## Ce qui change

- Le connecteur MCP existant accepte Claude et ChatGPT, sans deuxième serveur ni nouvelle base.
- Les deux assistants externes disposent des mêmes outils MCP existants : tarifs, calculs, clients, documents, suivi, mémoire et préparation de documents. Les annotations distinguent les lectures des opérations qui créent ou modifient un document.
- Le moteur OpenAI dans UniC utilise les outils de l'AgentSession existante, avec les mêmes validations métier. Le choix concerne le moteur principal ; les services spécialisés (vision, voix, recherche, etc.) conservent leurs intégrations propres.
- Dans Paramètres > Moteurs IA, le propriétaire choisit Auto, Claude ou OpenAI. Auto conserve l'ordre historique des fournisseurs. Un choix explicite ne bascule pas silencieusement vers un autre moteur principal.
- Dans la conversation, le choix ponctuel du moteur et l'option de collaboration ne valent que pour la prochaine demande. Une demande hors ligne avec ces options attend une connexion plutôt que d'être mise en file sans ses options.
- La collaboration donne le même dossier à Claude et OpenAI, puis chacun relit l'avis de l'autre. Ces consultations n'exécutent pas d'outils. Le moteur principal reçoit les contributions et reste le seul exécutant des outils UniC. Les avis manquants et désaccords sont signalés.
- Les jetons OpenAI sont enregistrés séparément. Leur coût est marqué non chiffré, jamais présenté comme gratuit ni déduit du crédit Anthropic. La facture exacte reste chez le fournisseur.

## 1. Préparer le serveur

Déployer la version contenant ces changements avec le circuit de pull request et de déploiement habituel du dépôt. La présence du code dans GitHub ne prouve pas que le serveur Render l'exécute déjà.

Pour le moteur intégré, définir dans les variables d'environnement du serveur :

| Variable existante | Usage |
| --- | --- |
| `OPENAI_API_KEY` | Clé du projet OpenAI autorisé à utiliser les modèles choisis. À saisir dans la console d'hébergement, jamais dans un chat, un commit ou une capture. |
| `OPENAI_BASE_URL` | Base d'API compatible OpenAI. Pour OpenAI : `https://api.openai.com/v1`. |
| `OPENAI_MODEL` | Identifiant exact d'un modèle disponible sur ce projet et prenant en charge les appels d'outils. Les modèles GPT-6 utilisent Responses ; les modèles compatibles existants conservent Chat Completions. Le réglage existant n'est pas remplacé automatiquement. |
| `ANTHROPIC_API_KEY` | Clé Claude déjà utilisée par UniC, nécessaire à la collaboration entre fournisseurs. |
| `LLM_ENABLED` | Interrupteur existant des appels IA. `false` coupe les appels ; la présence d'une clé ne le contourne pas. |
| `UNIC_PUBLIC_URL` | Origine HTTPS canonique du serveur, utilisée pour les métadonnées et retours OAuth. Employer la même origine lors de la création du connecteur. |

Les abonnements ChatGPT et Claude ne sont pas transférés dans ces clés API. Les appels des moteurs intégrés sont facturés séparément. Une clé configurée est affichée comme telle ; aucun appel payant n'est lancé pour prétendre qu'elle a été testée.

La connexion MCP de ChatGPT à UniC utilise le compte UniC du propriétaire. Elle ne nécessite pas d'utiliser la clé OpenAI du moteur intégré pour les lectures et opérations métier qui ne font pas elles-mêmes appel à un moteur.

## 2. Connecter ChatGPT à UniC

1. Dans UniC, ouvrir **Paramètres > Connecteurs > Claude & ChatGPT** (route historique `/claude`). Activer le connecteur et copier l'adresse affichée par le serveur. Elle se termine par `/mcp`.
2. Sur **ChatGPT web**, ouvrir **Plugins > + > Add custom MCP server**. Les droits de création de connecteurs personnalisés de l'espace s'appliquent ; en Business, cette création est réservée aux administrateurs et propriétaires.
3. Donner le nom **UniC IA**, coller l'adresse HTTPS exacte et choisir **OAuth**. Le serveur publie ses métadonnées de découverte et l'inscription dynamique du client.
4. Créer le plugin, examiner les outils découverts et l'installer. Terminer l'autorisation sur l'écran de connexion UniC avec son e-mail et son mot de passe. Ne jamais transmettre ce mot de passe à l'assistant.
5. Dans une nouvelle conversation ChatGPT, sélectionner UniC IA avec `@`, puis commencer par une lecture : « Liste mes derniers devis avec leur statut. » Vérifier les résultats dans UniC avant une première création de brouillon.

La procédure officielle de création d'un connecteur personnalisé est actuellement disponible sur le web, pas dans l'application mobile ChatGPT. Les menus peuvent varier selon les règles de l'espace.

### Détails OAuth utiles au diagnostic

Le serveur annonce l'identification d'émetteur RFC 9207 et renvoie `iss` sur les réponses OAuth. Le callback ChatGPT admis est exactement :

`https://chatgpt.com/connector_platform_oauth_redirect`

Il n'existe aucun joker sur le domaine ChatGPT. Les codes sont liés au client inscrit, à l'adresse de retour, à la ressource `/mcp`, à l'émetteur et au vérificateur PKCE S256. Les inscriptions sont persistées dans le magasin de réglages existant. Le jeton « ChatGPT (connecteur) » est limité à MCP ; il n'ouvre pas l'API générale de l'application.

Si ChatGPT affiche un callback contenant `/connector/oauth/` au lieu de celui ci-dessus, vérifier que la nouvelle version est déployée et que ChatGPT a relu les métadonnées OAuth après la mise à jour. Ne pas élargir la liste des destinations pour masquer une erreur de déploiement ou d'émetteur.

Les sessions Claude déjà émises restent utilisables. Les anciennes inscriptions de clients OAuth n'étaient pas persistées : lors d'une prochaine autorisation, un ancien connecteur Claude peut devoir être supprimé puis recréé côté client pour obtenir une inscription persistée. Cette opération ne supprime pas les données UniC.

La durée de session existante est conservée. Aucun mécanisme de refresh token n'est ajouté : après expiration, le propriétaire se réauthentifie. L'écran des appareils permet de révoquer une session. Couper le connecteur commun bloque l'accès MCP des deux assistants.

## 3. Utiliser OpenAI dans UniC

1. Ouvrir **Paramètres > Moteurs IA**, puis actualiser l'état après configuration du serveur.
2. Vérifier le modèle et l'état OpenAI. « Configuré » signifie que la clé est présente, pas qu'un appel réel a déjà réussi.
3. Choisir OpenAI comme moteur par défaut, ou le sélectionner seulement pour une demande dans le menu du moteur de la conversation.
4. Faire une première demande simple, puis vérifier l'usage réel et la facture sur la plateforme du fournisseur.

Le moteur emploie Responses pour les modèles GPT-6 qui l'exigent, et conserve Chat Completions pour les modèles compatibles existants. Il ne tente pas un autre protocole après un échec. Les schémas d'outils UniC sont convertis, leurs résultats sont renvoyés au modèle et les mêmes appels identifiés ne sont pas réexécutés. Le contexte de raisonnement et les résultats d'outils sont préservés entre les étapes Responses, sans création d'une deuxième conversation métier. Si un fournisseur échoue après qu'un outil a pu agir, la demande n'est pas rejouée chez un autre fournisseur. Les limites d'étapes restent explicites ; une limite atteinte n'annule pas les opérations déjà enregistrées.

Les conversations sont celles d'UniC et utilisent son contexte métier. Cette intégration ne copie pas automatiquement l'historique de cette conversation ChatGPT, les souvenirs de ChatGPT ou les discussions de claude.ai dans l'application.

## 4. Faire collaborer les moteurs

Dans la conversation UniC, cocher **Faire travailler Claude et OpenAI ensemble sur cette demande**. Les deux clés doivent être configurées et l'IA activée.

Exemple : « Examine le dossier du projet, compare les solutions techniques et les risques, puis prépare un plan de travail et un devis brouillon à partir de mes tarifs. »

Le mode ajoute jusqu'à quatre consultations d'analyse/relecture avant la réponse du moteur principal. Le compteur d'usage enregistre les fournisseurs concernés. Le mode reste ponctuel et ne crée pas d'agent autonome permanent, de calendrier de tâches ou d'engagement de dépense récurrente.

La revue porte sur le dossier fourni à ce tour : client/projet, fichiers, échanges récents, documents, base et mémoire ont des budgets séparés. Les sections abrégées sont signalées comme des extraits. Une revue ne signifie donc pas que les deux modèles ont lu intégralement tous les fichiers de l'entreprise ; le moteur principal peut ensuite consulter les outils UniC pour compléter les informations.

Les outils de l'application conservent leurs validations. La connexion externe fournit la parité avec le connecteur Claude existant ; elle ne donne pas accès aux secrets du serveur, à son administration complète ou à des actions métier non exposées par MCP. Les contributions au code passent par GitHub et le circuit normal de branche, tests et pull request.

## Vérifications et activation finale

Tests automatisés sans clés réelles : OAuth ChatGPT et Claude, refus des retours trompeurs, PKCE et audience, isolation/revocation des sessions, boucle OpenAI d'outils, choix du moteur, reprise après erreur, collaboration sans outils dans les consultations et comptage séparé. La compilation TypeScript, les tests frontend existants et la construction de l'interface vérifient les raccords de l'application.

Un test réel après déploiement reste nécessaire pour confirmer les identifiants du compte UniC, les droits de l'espace ChatGPT, les modèles disponibles sur les comptes API et la connectivité du serveur. Ne pas considérer la connexion comme active sur la seule base des tests locaux.

## Références officielles

- [Authentification des serveurs MCP OpenAI](https://developers.openai.com/plugins/build/auth)
- [Connexion des serveurs MCP personnalisés dans ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
- [Appels d'outils OpenAI](https://developers.openai.com/api/docs/guides/function-calling)
