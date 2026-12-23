#!/bin/sh
# Runs the JavaScript framework tests against the packed SDK, as an application would install it.
# The versions are the ones named in docs/SDK_GUIDE.md. LATEST=1 installs the newest releases.
# Needs Node.js 24 or later (it runs the TypeScript file directly) and `npm ci` in sdks/typescript.
set -eu
cd "$(dirname "$0")/../../.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
(cd sdks/typescript && npm run build >/dev/null 2>&1 && npm pack --silent --pack-destination "$work" >/dev/null)
packages="@mastra/core@1.91.0 ai@7.1.18 @ai-sdk/openai@4.0.143 zod@4"
[ -z "${LATEST:-}" ] || packages="@mastra/core ai @ai-sdk/openai zod"
# The test imports packages from its own directory, so it is copied next to them, at the same
# depth as in the repository because it also uses the fake server of the SDK tests.
mkdir -p "$work/testing/integrations/node" "$work/sdks/typescript/test"
cp testing/integrations/node/frameworks.test.ts "$work/testing/integrations/node/"
mkdir "$work/sdks/typescript/test/helpers"
for helper in fake-server fake-pricing; do
	sed "s#'../../src/index.js'#'usagegate-sdk'#; s#'./fake-pricing.js'#'./fake-pricing.ts'#" \
		"sdks/typescript/test/helpers/$helper.ts" >"$work/sdks/typescript/test/helpers/$helper.ts"
done
cd "$work"
echo '{"private":true,"type":"module"}' >package.json
# shellcheck disable=SC2086 # one word per package
npm install --silent --no-audit --no-fund --ignore-scripts ./*.tgz $packages
MASTRA_TELEMETRY_DISABLED=1 node --test testing/integrations/node/frameworks.test.ts
