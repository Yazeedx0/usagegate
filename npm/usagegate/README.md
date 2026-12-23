# usagegate (npm launcher)

Zero-config local demo for [UsageGate](https://github.com/Yazeedx0/usagegate).

**Not published yet.** From a checkout, run `node npm/usagegate/bin/usagegate.js demo`. After
publication:

```bash
npx usagegate demo
```

Starts an isolated Docker stack (project `usagegate-demo`) with PostgreSQL, the UsageGate
API/workers, the synthetic 90-day demo dataset and the live console at
`http://localhost:8491`. Requires Docker with the Compose v2 plugin; no API keys, signup,
external services or paid model calls are used.

```bash
npx usagegate demo --no-open
npx usagegate demo traffic --requests 1000 --budget 10
npx usagegate demo --clean
```

The launcher uses a local checkout when present (building the demo image locally) and
otherwise needs an existing `usagegate-demo:local` image, because no image is published yet.
