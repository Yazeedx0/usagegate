#!/bin/sh
# Checks the format, compiles with static analysis, tests, documents and packages every module, and
# uses the packages from a project of their own. Run it inside the toolchain container:
# scripts/jdk.sh scripts/check.sh
set -eu
cd "$(dirname -- "$0")/.."
export USAGEGATE_REQUIRE_CONFORMANCE=1
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

jdk=$(java -XshowSettings:properties -version 2>&1 | sed -n 's/.*java.specification.version = //p')
# The javadoc tool of JDK 17 misses the comments of records with a compact constructor. The packages
# are built with the newer JDK, which also runs the static analysis.
skip_javadoc=false
[ "$jdk" -ge 21 ] || skip_javadoc=true
echo "== build and test on JDK $jdk"
# Not installed, so that the packaging test cannot find the artifacts in the shared local repository.
mvn -B -ntp clean spotless:check deploy -Dmaven.install.skip=true -Dmaven.javadoc.skip=$skip_javadoc \
	"-DaltDeploymentRepository=built::file://$work/built"

echo "== packaging"
cp -r packaging "$work/app"
# The download cache is only a second source: what is not in it comes from Maven Central.
output=$(cd "$work/app" && mvn -B -q -ntp compile exec:java "-Dbuilt.repository=file://$work/built" \
	"-Dmaven.repo.local=$work/m2" -Dmaven.repo.local.tail=/root/.m2/repository \
	-Dmaven.repo.local.tail.ignoreAvailability=true 2>&1) || { echo "$output"; exit 1; }
echo "$output"
echo "$output" | grep -qx 'quoted text-embedding-3-small true'
for module in usagegate usagegate-openai usagegate-anthropic; do
	test -f "$work/m2/io/github/yazeedx0/$module/0.1.0/$module-0.1.0.jar"
	test -f "$work/built/io/github/yazeedx0/$module/0.1.0/$module-0.1.0-sources.jar"
	$skip_javadoc || test -f "$work/built/io/github/yazeedx0/$module/0.1.0/$module-0.1.0-javadoc.jar"
done
echo "== ok"
