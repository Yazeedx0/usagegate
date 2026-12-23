#!/bin/sh
# Runs the framework tests, each framework in its own environment because their dependencies
# conflict. The versions are the ones named in docs/SDK_GUIDE.md. With LATEST=1 the newest
# releases are installed instead, to find out whether a framework changed.
#
#   sh testing/integrations/run.sh [test name ...]
set -eu
cd "$(dirname "$0")/../.."
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
export PYTHONPATH=.:packages/usagegate/tests:packages/usagegate-core/tests:testing/integrations

packages() {
	case $1 in
	openai_agents) echo "openai-agents==0.29.0" ;;
	langchain) echo "langchain-openai==1.8.11 langchain-anthropic==1.9.2 langgraph==1.3.5" ;;
	pydantic_ai) echo "pydantic-ai-slim[openai,anthropic,google]==2.83.0" ;;
	llama_index) echo "llama-index-llms-openai==0.9.1" ;;
	google_adk) echo "google-adk==2.17.1" ;;
	crewai) echo "crewai==1.15.54" ;;
	temporal) echo "temporalio==1.38.0" ;;
	*) echo "unknown framework: $1" >&2 && return 1 ;;
	esac
}

[ $# -gt 0 ] || set -- openai_agents langchain pydantic_ai llama_index google_adk crewai temporal
failed=
for name in "$@"; do
	echo "== $name"
	wanted=$(packages "$name")
	[ -z "${LATEST:-}" ] || wanted=$(echo "$wanted" | sed 's/==[^ ]*//g')
	uv venv -q --python 3.12 "$root/$name"
	python="$root/$name/bin/python"
	# shellcheck disable=SC2086 # one word per requirement
	uv pip install -q --python "$python" $wanted openai anthropic google-genai httpx httpx2 \
		anyio hypothesis pytest -e packages/usagegate-core -e packages/usagegate
	"$python" -m pytest -q -p no:cacheprovider -c /dev/null --rootdir testing/integrations \
		"testing/integrations/test_$name.py" || failed="$failed $name"
done
[ -z "$failed" ] || { echo "failed:$failed" >&2; exit 1; }
