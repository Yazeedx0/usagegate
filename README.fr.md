<div align="center">

<img src="website/public/social.png" alt="UsageGate : des budgets pour les appels d’IA qui refusent au lieu de signaler" width="820">

<h3>Maîtrisez les dépenses d’IA sans passerelle.</h3>

<p>
Des budgets auto-hébergés pour vos appels à OpenAI, Anthropic et Gemini.<br>
UsageGate réserve l’argent <em>avant</em> que l’appel ne quitte votre application. Quand le budget est épuisé, l’appel suivant est refusé.
</p>

<p>
  <a href="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml/badge.svg?branch=development"></a>
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Python 3.11 to 3.15" src="https://img.shields.io/badge/python-3.11--3.15-3776ab">
  <img alt="Node.js 22.13 or newer" src="https://img.shields.io/badge/node-%E2%89%A5%2022.13-339933">
  <img alt="PostgreSQL 15 to 17" src="https://img.shields.io/badge/postgresql-15--17-4169e1">
  <a href="#statut"><img alt="Status: v1.0 preview" src="https://img.shields.io/badge/status-v1.0%20preview-orange"></a>
</p>

<p>
  <a href="#essayer">Essayer</a> ·
  <a href="#lajouter-à-votre-application">L’ajouter à votre application</a> ·
  <a href="#fonctionnement">Fonctionnement</a> ·
  <a href="#lhéberger">L’héberger</a> ·
  <a href="#statut">Statut</a> ·
  <a href="docs/README.md">Documentation</a>
</p>

<p><a href="README.md">English</a> · <a href="docs/i18n/README.zh.md">简体中文</a> · <a href="docs/i18n/README.ja.md">日本語</a> · <a href="docs/i18n/README.ko.md">한국어</a> · <a href="docs/i18n/README.es.md">Español</a> · <a href="docs/i18n/README.pt.md">Português</a> · Français · <a href="docs/i18n/README.de.md">Deutsch</a> · <a href="docs/i18n/README.ru.md">Русский</a> · <a href="docs/i18n/README.tr.md">Türkçe</a> · <a href="README.ar.md">العربية</a> · <a href="docs/i18n/README.hi.md">हिन्दी</a> · <a href="docs/i18n/README.id.md">Indonesia</a></p>

</div>

## Pourquoi

Il reste **10 $** à un client. Mille workers vérifient le solde au même instant, chacun voit 10 $ et chacun envoie un appel à 1 $. Vous venez de dépenser **1 000 $**.

UsageGate vérifie et réserve dans une seule transaction PostgreSQL, pour tous les budgets concernés. Dans la même situation, **10 appels passent et 990 sont refusés avant d’atteindre un fournisseur**. C’est un [test de ce dépôt](docs/sdks/CONFORMANCE.md), exécuté avec des clients Python et TypeScript en même temps.

- **Sans proxy.** Votre application garde son client fournisseur et ses clés. Les prompts et les réponses ne passent jamais par UsageGate.
- **Des budgets imbriqués.** Organisation, projet, équipe, client, agent, session. L’appel doit tenir dans chacun, sinon rien n’est réservé.
- **Honnête sur l’incertitude.** Si un flux s’interrompt ou qu’un processus plante, l’argent reste réservé jusqu’à preuve du coût réel.
- **Des comptes vérifiables.** Un registre en partie double où l’on ne fait qu’ajouter, en milliardièmes de dollar entiers. Une correction est une nouvelle écriture, jamais une modification.
- **Une seule dépendance.** PostgreSQL. Ni Redis, ni Kafka, ni Kubernetes requis.

## Essayer

Il vous faut Docker et [uv](https://docs.astral.sh/uv/). Ni clé d’API ni inscription : la démo n’appelle aucun fournisseur.

```bash
git clone https://github.com/Yazeedx0/usagegate && cd usagegate
uv run usagegate demo
```

La console s’ouvre sur `http://localhost:8491` avec 90 jours de données synthétiques. Essayez ensuite de dépasser un budget de 10 $ avec 1 000 appels :

```bash
uv run usagegate demo traffic --requests 1000 --budget 10
```

Pour tout supprimer : `uv run usagegate demo --clean`.

![La console UsageGate, avec des données de démonstration](docs/assets/readme/overview.png)

## L’ajouter à votre application

Enveloppez l’appel que vous faites déjà. Vous récupérez l’objet de réponse d’origine du fournisseur.

**Python**

```python
import os

import usagegate
from openai import OpenAI

client = OpenAI()
ug = usagegate.Client(
    server_url="http://127.0.0.1:8491",
    api_key=os.environ["USAGEGATE_API_KEY"],
    spool_dir="./spool",  # local persistent disk
)

try:
    reply = ug.openai.chat(
        client,
        tags={"project": "ai-tutor"},
        model="gpt-4o-mini",
        max_tokens=256,
        messages=[{"role": "user", "content": "Explain compound interest."}],
    )
    print(reply.choices[0].message.content)
except usagegate.BudgetExceeded as exc:
    print(f"Refused, nothing was sent: {exc}")
```

<details>
<summary><strong>TypeScript</strong></summary>

```ts
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const client = new OpenAI();
const ug = new UsageGateClient({
  serverUrl: 'http://127.0.0.1:8491',
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: './spool', // local persistent disk
});

const reply = await openai(ug).chat(
  client,
  {
    model: 'gpt-4o-mini',
    max_tokens: 256,
    messages: [{ role: 'user', content: 'Explain compound interest.' }],
  },
  { tags: { project: 'ai-tutor' } },
);
console.log(reply.choices[0]?.message.content);
await ug.close();
```

</details>

> [!IMPORTANT]
> Les paquets Python sont sur PyPI : `pip install usagegate`. Rien n’est encore publié sur npm, Maven Central ou un registre de conteneurs : installez le SDK TypeScript (`npm ci && npm run build && npm pack` dans `sdks/typescript`) et construisez le serveur depuis un clone. Le paquet `@usagegate/sdk` présent sur npm n’est pas le nôtre.

| Fournisseur | Python et TypeScript |
|---|---|
| OpenAI | Chat Completions, Responses, Embeddings |
| Anthropic | Messages |
| Google Gemini | `generateContent` |

Le streaming est pris en charge partout sauf pour les embeddings, et les deux SDK fonctionnent aussi avec les [points d’accès compatibles OpenAI](docs/PROVIDER_MATRIX.md). TypeScript ajoute le Vercel AI SDK.

Pour aller plus loin : [guide Python](docs/SDK_GUIDE.md) · [guide TypeScript](sdks/typescript/README.md) · [exemples](examples/README.md)

## Fonctionnement

```mermaid
flowchart LR
    A[Votre application<br/>+ SDK UsageGate] ==>|prompt, réponse, clé fournisseur| P[OpenAI · Anthropic · Gemini]
    A -.->|prix et tags| M[Serveur UsageGate]
    M -.-> D[(PostgreSQL)]
    D -.-> C[Console, alertes,<br/>rapprochement]
```

1. **Borner.** Le SDK calcule le coût maximal possible de l’appel.
2. **Réserver.** Le serveur réserve ce montant dans chaque budget concerné, ou refuse.
3. **Envoyer.** Le SDK note son intention sur le disque local, puis appelle directement le fournisseur.
4. **Régler.** L’usage réel remplace la réservation, et la différence est libérée.

Si le serveur ne peut pas répondre, l’appel n’est pas envoyé. En cas de panne, UsageGate refuse.

### De quoi dépend la limite

La limite tient quand les appels passent par le SDK, que la borne de prix est juste, et que la base de données et le journal local conservent ce qu’ils ont confirmé. Le code qui contourne le SDK contourne la limite. La [sémantique des pannes](docs/FAILURE_SEMANTICS.md) donne l’exposition dans chaque cas.

### Est-ce pour vous ?

| Vous voulez | Utilisez |
|---|---|
| Des limites fermes dans votre propre code, avec un trafic direct | **UsageGate** |
| Un routage central, des identifiants partagés ou l’inspection du trafic | Une passerelle LLM |
| Des traces et des rapports de coûts après coup | Un outil d’observabilité |

### Comparé à LiteLLM

LiteLLM est une passerelle d’IA mature, et elle gère aussi des budgets. Par défaut, elle [réserve également le coût estimé](https://docs.litellm.ai/docs/proxy/budget_reservation) avant chaque appel. La différence tient au trajet des appels, et à ce qui se passe quand le coût est inconnu.

| | Proxy LiteLLM | UsageGate |
|---|---|---|
| Trajet d’un appel | Par le proxy | Directement vers le fournisseur |
| Appel expiré après son envoi | Les requêtes échouées sont réglées à 0 $ | Reste compté jusqu’à preuve du coût |
| Il reste moins que ce que l’appel exige | Admis avec une réservation réduite, sauf si le mode [fail-closed](https://docs.litellm.ai/docs/proxy/fail_closed_budgets) est actif | Refusé |
| Où vivent les réservations | Compteurs partagés via Redis | Une transaction PostgreSQL |
| Système de budgets injoignable | Admis selon la dépense encore lisible, sauf si le mode fail-closed est actif | Refusé |
| Code qui contourne l’outil | Peut être bloqué, si seul le proxy détient les clés | Non limité |
| Routage, repli, cache, clés partagées | Oui | Non |
| Maturité | Largement utilisé | Aperçu |

**Choisissez LiteLLM** si vous voulez une seule passerelle pour de nombreux modèles, ou un outil mature dès aujourd’hui.
**Choisissez UsageGate** si les appels doivent aller directement au fournisseur, et qu’un appel sans réponse ne doit pas être enregistré comme gratuit.

Cette prudence a un prix : un appel échoué qui était en fait gratuit, comme une erreur de limite de débit, consomme aussi du budget jusqu’à sa résolution.

<sub>D’après la documentation de LiteLLM, consultée le 22 décembre 2026. Nous n’avons pas comparé les deux outils par des mesures. Une erreur ? Ouvrez un ticket.</sub>

## L’héberger

Docker Compose est l’installation principale : une image, un PostgreSQL. L’installateur génère les secrets, lance les migrations et démarre la console :

```bash
./install.sh
```

`usagegate doctor` vérifie le résultat, et `backup`, `restore` et `upgrade` sont intégrés. Pour utiliser votre propre PostgreSQL, voir le [guide de déploiement](docs/DEPLOYMENT.md). Il existe aussi un chart Helm, mais il est expérimental et n’a jamais tourné sur un vrai cluster.

## Statut

**Aperçu v1.0.** L’ensemble fonctionne de bout en bout, mais n’a pas encore fait ses preuves en production.

| Fonctionne aujourd’hui | Pas encore là |
|---|---|
| Budgets imbriqués atomiques et forfaits clients | Paquets et images publiés |
| SDK Python et TypeScript | Mode strict : il exige une borne de prix vérifiée, et aucun fournisseur n’en a encore |
| Registre, règlement et rapprochement | Baux hors ligne et fail-open sur demande explicite |
| Console, alertes et API de gestion | Mesures sur du matériel serveur |
| Commandes de sauvegarde, restauration et mise à niveau | Un audit de sécurité externe |

**Mesuré sur un ordinateur portable, avec de faux fournisseurs :**

- 5 000 processus tués sur 5 000 ont laissé les comptes conformes à la spécification ([méthode](docs/benchmarks/B5_CRASHES.md))
- 0 réservation confirmée perdue sur 63 172 lors de bascules de base de données, avec réplication synchrone ([méthode](docs/benchmarks/B4_FAILOVER.md))
- Un appel protégé ajoute 36,7 ms au 99e centile. L’objectif est de 15 ms : **il n’est pas atteint** ([méthode](docs/benchmarks/B9_OVERHEAD.md))

## Documentation

La documentation détaillée est en anglais.

| | |
|---|---|
| **Intégrer** | [SDK Python](docs/SDK_GUIDE.md) · [SDK TypeScript](sdks/typescript/README.md) · [API de gestion](docs/MANAGEMENT_API.md) |
| **Exploiter** | [Déploiement](docs/DEPLOYMENT.md) · [Exploitation](docs/BACKEND_OPERATIONS.md) · [Sauvegarde et restauration](docs/deployment/BACKUP_RESTORE.md) |
| **Comprendre** | [Architecture](docs/ARCHITECTURE.md) · [Invariants financiers](docs/FINANCIAL_INVARIANTS.md) · [Sémantique des pannes](docs/FAILURE_SEMANTICS.md) |
| **Argent** | [Tarification](docs/PRICING.md) · [Fournisseurs](docs/PROVIDERS.md) · [Rapprochement](docs/RECONCILIATION.md) |

## Contribuer

Signalements de bugs, correctifs de fournisseurs et documentation sont les bienvenus. [CONTRIBUTING.md](CONTRIBUTING.md) décrit l’installation, les vérifications et les règles du code qui touche à l’argent.

Vous avez trouvé une faille de sécurité ? N’ouvrez pas de ticket public : [signalez-la en privé](https://github.com/Yazeedx0/usagegate/security/advisories/new).

## Licence

[Apache-2.0](LICENSE). Voir aussi [NOTICE](NOTICE).
