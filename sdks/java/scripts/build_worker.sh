#!/bin/sh
# Builds the worker of testing/cross_language/java in the toolchain container. The class path of the
# worker is then target/*:target/lib/* in that directory.
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
exec "$sdk/scripts/jdk.sh" mvn -B -q -ntp -pl :usagegate-cross-language -am \
	-DskipTests -Dmaven.javadoc.skip=true -Dmaven.source.skip=true package
