<div align="center">

<img src="website/public/social.png" alt="UsageGate: ميزانيات لاستدعاءات الذكاء الاصطناعي ترفض التجاوز بدل أن تكتفي بالإبلاغ عنه" width="820">

<h3>تحكّم في إنفاق الذكاء الاصطناعي دون بوابة وسيطة.</h3>

<p dir="rtl">
ميزانيات تستضيفها بنفسك لاستدعاءات OpenAI وAnthropic وGemini.<br>
يحجز UsageGate المبلغ <em>قبل</em> أن يغادر الاستدعاء تطبيقك. وعندما تنفد الميزانية، يُرفض الاستدعاء التالي.
</p>

<p>
  <a href="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml/badge.svg?branch=development"></a>
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Python 3.11 to 3.15" src="https://img.shields.io/badge/python-3.11--3.15-3776ab">
  <img alt="Node.js 22.13 or newer" src="https://img.shields.io/badge/node-%E2%89%A5%2022.13-339933">
  <img alt="PostgreSQL 15 to 17" src="https://img.shields.io/badge/postgresql-15--17-4169e1">
  <a href="#الحالة"><img alt="Status: v1.0 preview" src="https://img.shields.io/badge/status-v1.0%20preview-orange"></a>
</p>

<p dir="rtl">
  <a href="#التجربة">التجربة</a> ·
  <a href="#أضفه-إلى-تطبيقك">أضفه إلى تطبيقك</a> ·
  <a href="#كيف-يعمل">كيف يعمل</a> ·
  <a href="#استضفه-بنفسك">استضفه بنفسك</a> ·
  <a href="#الحالة">الحالة</a> ·
  <a href="docs/README.md">الوثائق</a>
</p>

<p><a href="README.md">English</a> · <a href="docs/i18n/README.zh.md">简体中文</a> · <a href="docs/i18n/README.ja.md">日本語</a> · <a href="docs/i18n/README.ko.md">한국어</a> · <a href="docs/i18n/README.es.md">Español</a> · <a href="docs/i18n/README.pt.md">Português</a> · <a href="README.fr.md">Français</a> · <a href="docs/i18n/README.de.md">Deutsch</a> · <a href="docs/i18n/README.ru.md">Русский</a> · <a href="docs/i18n/README.tr.md">Türkçe</a> · العربية · <a href="docs/i18n/README.hi.md">हिन्दी</a> · <a href="docs/i18n/README.id.md">Indonesia</a></p>

</div>

<div dir="rtl">

## لماذا

بقي لدى أحد عملائك **10 دولارات**. يفحص ألف عامل الرصيد في اللحظة نفسها، فيرى كل منهم 10 دولارات ويرسل استدعاءً بدولار واحد. لقد أنفقت للتو **1,000 دولار**.

يفحص UsageGate الرصيد ويحجز المبلغ في معاملة PostgreSQL واحدة، في كل ميزانية تنطبق على الاستدعاء. وفي الحالة نفسها **تمر 10 استدعاءات ويُرفض 990 قبل أن تصل إلى المزوّد**. هذا [اختبار موجود في هذا المستودع](docs/sdks/CONFORMANCE.md)، ويعمل بعملاء Python وTypeScript معاً.

- **دون وسيط.** يحتفظ تطبيقك بعميل المزوّد ومفاتيحه. لا تمر الطلبات ولا الردود عبر UsageGate.
- **ميزانيات متداخلة.** المؤسسة والمشروع والفريق والعميل والوكيل والجلسة. يحتاج الاستدعاء إلى رصيد فيها كلها، وإلا فلا يُحجز شيء.
- **صريح بشأن ما لا يعرفه.** إذا انقطع البث أو تعطلت العملية، يبقى المبلغ محجوزاً حتى يظهر دليل على التكلفة.
- **دفاتر قابلة للتدقيق.** دفتر بالقيد المزدوج لا يقبل إلا الإضافة، بأجزاء صحيحة من مليار من الدولار. التصحيح قيد جديد، وليس تعديلاً.
- **اعتمادية واحدة.** PostgreSQL فقط. لا حاجة إلى Redis أو Kafka أو Kubernetes.

## التجربة

تحتاج إلى Docker و[uv](https://docs.astral.sh/uv/). لا مفاتيح API ولا تسجيل، فالعرض التجريبي لا يتصل بأي مزوّد.

</div>

```bash
git clone https://github.com/Yazeedx0/usagegate && cd usagegate
uv run usagegate demo
```

<div dir="rtl">

تُفتح لوحة التحكم على `http://localhost:8491` مع بيانات اصطناعية لمدة 90 يوماً. ثم حاول تجاوز ميزانية 10 دولارات بألف استدعاء:

</div>

```bash
uv run usagegate demo traffic --requests 1000 --budget 10
```

<div dir="rtl">

لإزالة كل شيء: `uv run usagegate demo --clean`

</div>

![لوحة تحكم UsageGate ببيانات تجريبية](docs/assets/readme/overview.png)

<div dir="rtl">

## أضفه إلى تطبيقك

غلّف الاستدعاء الذي تجريه أصلاً، وستحصل على كائن الرد الأصلي من المزوّد.

**Python**

</div>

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

<div dir="rtl">

**مهم:** حزم Python منشورة على PyPI: `pip install usagegate`. لم يُنشر شيء بعد على npm أو Maven Central أو أي سجل حاويات، لذا ثبّت SDK الخاص بـ TypeScript (`npm ci && npm run build && npm pack` داخل `sdks/typescript`) وابنِ الخادم من نسخة مستنسخة. حزمة `@usagegate/sdk` الموجودة على npm ليست لنا.

| المزوّد | Python وTypeScript |
|---|---|
| OpenAI | Chat Completions وResponses وEmbeddings |
| Anthropic | Messages |
| Google Gemini | `generateContent` |

البث مدعوم للجميع ما عدا Embeddings، وتعمل الحزمتان أيضاً مع [النقاط المتوافقة مع OpenAI](docs/PROVIDER_MATRIX.md). وتضيف حزمة TypeScript دعم Vercel AI SDK.

للمزيد: [دليل Python](docs/SDK_GUIDE.md) · [دليل TypeScript](sdks/typescript/README.md) · [أمثلة](examples/README.md)

## كيف يعمل

</div>

```mermaid
flowchart LR
    A[تطبيقك<br/>+ UsageGate SDK] ==>|الطلب والرد ومفتاح المزوّد| P[OpenAI · Anthropic · Gemini]
    A -.->|السعر والوسوم| M[خادم UsageGate]
    M -.-> D[(PostgreSQL)]
    D -.-> C[اللوحة والتنبيهات<br/>والمطابقة]
```

<div dir="rtl">

1. **التقدير.** تحسب الحزمة أقصى تكلفة ممكنة للاستدعاء.
2. **الحجز.** يحجز الخادم هذا المبلغ في كل ميزانية مطابقة، أو يرفض.
3. **الإرسال.** تسجّل الحزمة نيتها على القرص المحلي، ثم تتصل بالمزوّد مباشرة.
4. **التسوية.** يحل الاستخدام الفعلي محل الحجز، ويُحرَّر الفرق.

إذا لم يستطع الخادم الرد، فلا يُرسل الاستدعاء. الرفض هو السلوك الافتراضي عند الفشل.

### على ماذا يعتمد الحد

يصمد الحد عندما تمر الاستدعاءات عبر الحزمة، ويكون تقدير السعر الأقصى صحيحاً، وتحتفظ قاعدة البيانات والسجل المحلي بما أكّدا حفظه. الكود الذي يتجاوز الحزمة يتجاوز الحد. توضح [دلالات الفشل](docs/FAILURE_SEMANTICS.md) حجم التعرض في كل حالة.

### هل يناسبك؟

| ما تريده | استخدم |
|---|---|
| حدود صارمة في كود تملكه، مع بقاء الاتصال مباشراً | **UsageGate** |
| توجيه مركزي أو مفاتيح مشتركة أو فحص حركة البيانات | بوابة LLM |
| تتبع وتقارير تكلفة بعد وقوعها | أداة مراقبة |

### مقارنة مع LiteLLM

يُعدّ LiteLLM بوابة ذكاء اصطناعي ناضجة، ولديها ميزانيات أيضاً، وهي [تحجز التكلفة المقدّرة](https://docs.litellm.ai/docs/proxy/budget_reservation) افتراضياً قبل كل استدعاء. الفرق هو مسار الاستدعاء، وما يحدث عندما تكون التكلفة مجهولة.

| | وسيط LiteLLM | UsageGate |
|---|---|---|
| مسار الاستدعاء | عبر الوسيط | إلى المزوّد مباشرة |
| استدعاء انتهت مهلته بعد إرساله | تُسوّى الطلبات الفاشلة بقيمة $0 | يبقى محسوباً حتى يظهر دليل على التكلفة |
| بقي رصيد أقل مما يحتاجه الاستدعاء | يُقبل بحجز أصغر، ما لم يُفعّل [الرفض عند الفشل](https://docs.litellm.ai/docs/proxy/fail_closed_budgets) | يُرفض |
| مكان الحجوزات | عدّادات مشتركة عبر Redis | معاملة PostgreSQL |
| تعذّر الوصول إلى نظام الميزانيات | يُقبل بناءً على الإنفاق الذي ما زال يستطيع قراءته، ما لم يُفعّل الرفض عند الفشل | يُرفض |
| كود يتجاوز الأداة | يمكن منعه إذا كانت مفاتيح المزوّد لدى الوسيط وحده | لا يخضع للحد |
| التوجيه والبدائل والتخزين المؤقت والمفاتيح المشتركة | نعم | لا |
| النضج | مستخدم على نطاق واسع | معاينة |

**اختر LiteLLM** إذا أردت بوابة واحدة لنماذج كثيرة، أو احتجت إلى أداة ناضجة اليوم.
**اختر UsageGate** إذا كان يجب أن تصل الاستدعاءات إلى المزوّد مباشرة، وألا يُسجَّل استدعاء بلا رد على أنه مجاني.

لهذا الحذر ثمن: الاستدعاء الفاشل الذي كان مجانياً فعلاً، مثل خطأ تجاوز المعدّل، يستهلك من الميزانية أيضاً حتى يُحسم أمره.

<sub>من وثائق LiteLLM، بتاريخ 22 ديسمبر 2026. لم نُجرِ قياساً مقارناً بين الأداتين. وجدت خطأً؟ افتح بلاغاً من فضلك.</sub>

## استضفه بنفسك

صورة واحدة وقاعدة PostgreSQL واحدة. يولّد المثبّت الأسرار، ويشغّل الترحيلات، ثم يبدأ لوحة التحكم:

</div>

```bash
./install.sh
```

<div dir="rtl">

يفحص `usagegate doctor` النتيجة، وأوامر `backup` و`restore` و`upgrade` مدمجة. لاستخدام خادم PostgreSQL لديك، راجع [دليل النشر](docs/DEPLOYMENT.md). يوجد أيضًا مخطط Helm، لكنه تجريبي ولم يُشغَّل على عنقود حقيقي قط.

## الحالة

**معاينة v1.0.** يعمل من البداية إلى النهاية، لكنه لم يُثبت بعد في بيئة إنتاج.

| يعمل اليوم | لم يكتمل بعد |
|---|---|
| ميزانيات متداخلة ذرّية وخطط للعملاء | حزم وصور منشورة |
| حزمتا Python وTypeScript | الوضع الصارم: يحتاج إلى حد سعر متحقق منه، ولا يوجد مزوّد متحقق منه بعد |
| الدفتر والتسوية والمطابقة | الحصص المحجوزة للعمل دون اتصال، والسماح الاختياري عند الفشل |
| لوحة التحكم والتنبيهات وواجهة الإدارة | قياسات على خوادم فعلية |
| أوامر النسخ الاحتياطي والاستعادة والترقية | مراجعة أمنية خارجية |

**قياسات على حاسوب محمول مع مزوّدين وهميين:**

- 5,000 من 5,000 عملية أُنهيت قسراً تركت الدفاتر كما تنص المواصفات ([المنهجية](docs/benchmarks/B5_CRASHES.md))
- لم يُفقد أي حجز مؤكد من أصل 63,172 عند تبديل قاعدة البيانات مع النسخ المتزامن ([المنهجية](docs/benchmarks/B4_FAILOVER.md))
- يضيف الاستدعاء المحمي 36.7 مللي ثانية عند المئين 99. الهدف 15، أي أن **هذا الهدف لم يتحقق** ([المنهجية](docs/benchmarks/B9_OVERHEAD.md))

## الوثائق

الوثائق المفصلة بالإنجليزية.

| | |
|---|---|
| **البناء** | [Python SDK](docs/SDK_GUIDE.md) · [TypeScript SDK](sdks/typescript/README.md) · [واجهة الإدارة](docs/MANAGEMENT_API.md) |
| **التشغيل** | [النشر](docs/DEPLOYMENT.md) · [العمليات](docs/BACKEND_OPERATIONS.md) · [النسخ الاحتياطي والاستعادة](docs/deployment/BACKUP_RESTORE.md) |
| **الفهم** | [المعمارية](docs/ARCHITECTURE.md) · [الثوابت المالية](docs/FINANCIAL_INVARIANTS.md) · [دلالات الفشل](docs/FAILURE_SEMANTICS.md) |
| **المال** | [التسعير](docs/PRICING.md) · [المزوّدون](docs/PROVIDERS.md) · [المطابقة](docs/RECONCILIATION.md) |

## المساهمة

نرحب ببلاغات الأخطاء وإصلاحات المزوّدين وتحسين الوثائق. يشرح [CONTRIBUTING.md](CONTRIBUTING.md) الإعداد والفحوص وقواعد الكود الذي يمس المال.

وجدت مشكلة أمنية؟ من فضلك لا تفتح بلاغاً عاماً، بل [أبلغ عنها بشكل خاص](https://github.com/Yazeedx0/usagegate/security/advisories/new).

## الترخيص

المشروع مرخّص بموجب [Apache-2.0](LICENSE). راجع أيضاً [NOTICE](NOTICE).

</div>
