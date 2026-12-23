#!/bin/sh
# Runs a command in the pinned JDK and Maven container, with the repository mounted read-only
# except for sdks/java and testing/cross_language/java. JAVA_VERSION selects the JDK (17 or 25).
# Usage: scripts/jdk.sh mvn -q test
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
repo=$(CDPATH='' cd -- "$sdk/../.." && pwd)
exec docker run --rm --init --name "usagegate-java-$$" \
	--cpus "${JAVA_CPUS:-3}" -m "${JAVA_MEMORY:-3g}" \
	-v "$repo:/repo:ro" -v "$sdk:/repo/sdks/java" \
	-v "$repo/testing/cross_language/java:/repo/testing/cross_language/java" \
	-v usagegate-java-m2:/root/.m2 \
	-w /repo/sdks/java "maven:3.10.3-eclipse-temurin-${JAVA_VERSION:-25}" "$@"
