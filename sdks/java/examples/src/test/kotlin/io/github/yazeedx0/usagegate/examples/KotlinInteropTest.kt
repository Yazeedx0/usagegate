package io.github.yazeedx0.usagegate.examples

import io.github.yazeedx0.usagegate.Bound
import io.github.yazeedx0.usagegate.BudgetExceededException
import io.github.yazeedx0.usagegate.Outcome
import io.github.yazeedx0.usagegate.RetryProfile
import io.github.yazeedx0.usagegate.Settlement
import io.github.yazeedx0.usagegate.testkit.TestClient
import io.github.yazeedx0.usagegate.usage.Usage
import java.io.ByteArrayOutputStream
import java.io.PrintStream
import java.nio.file.Files
import java.nio.file.Path
import org.jetbrains.kotlin.cli.common.ExitCode
import org.jetbrains.kotlin.cli.jvm.K2JVMCompiler
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertThrows
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir

class KotlinInteropTest {
    /** The explicit types compile only if the annotations of the SDK say the same. */
    @Test
    fun reservationsReadNaturally(@TempDir directory: Path) {
        TestClient(directory).use { client ->
            val bound: Bound =
                Bound.manual(1_000_000, Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o-mini")
            val requested: Map<String, String>? = bound.requested()
            assertEquals(null, requested)
            val outcome: Outcome =
                client.usageGate.reserve(bound).use { reservation ->
                    val answer: String =
                        reservation.run(RetryProfile.NONE, 0) { attempt ->
                            "answer ${attempt.number()}"
                        }
                    assertEquals("answer 1", answer)
                    reservation.settle(Settlement(TestClient.chatUsage(3, 4), 200, null))
                }
            assertEquals(Outcome.EXACT, outcome)
            client.server.deny(true)
            assertThrows(BudgetExceededException::class.java) { client.usageGate.reserve(bound) }
        }
    }

    private fun compile(directory: Path, body: String): Pair<ExitCode, String> {
        val source =
            Files.writeString(
                directory.resolve("Snippet.kt"),
                """
            import io.github.yazeedx0.usagegate.*
            import io.github.yazeedx0.usagegate.openai.UsageGateOpenAI
            import io.github.yazeedx0.usagegate.usage.*
            fun snippet(ug: UsageGate, bound: Bound, settled: Settled) { $body }
            """
                    .trimIndent(),
            )
        val messages = ByteArrayOutputStream()
        val code =
            K2JVMCompiler()
                .exec(
                    PrintStream(messages, true),
                    "-no-stdlib",
                    "-no-reflect",
                    "-classpath",
                    System.getProperty("java.class.path"),
                    "-d",
                    directory.resolve("out").toString(),
                    source.toString(),
                )
        return code to messages.toString()
    }

    /** Null mistakes are errors, not platform types that fail at run time. */
    @Test
    fun nullMistakesDoNotCompile(@TempDir directory: Path) {
        val (accepted, output) =
            compile(
                directory,
                "ug.reserve(bound).close(); val m: String? = settled.usage()?.model(); println(m); " +
                    "val c: Map<String, Any?>? = settled.usage()?.counters(); println(c)",
            )
        assertEquals(ExitCode.OK, accepted, output)
        for (mistake in
            listOf(
                "ug.reserve(null)",
                "ReserveOptions.customer(null)",
                "ReserveOptions.tags(mapOf(\"team\" to null))",
                "settled.usage().model()",
                "settled.usage()!!.counters().size",
                "bound.requested().size",
                "UsageGateOpenAI.wrap(null as com.openai.client.OpenAIClient?, ug.guard())",
            )) {
            val (code, messages) = compile(directory, mistake)
            assertEquals(ExitCode.COMPILATION_ERROR, code, mistake)
            assertTrue(
                listOf("null", "type mismatch", "nullable").any { it in messages.lowercase() },
                "$mistake failed for another reason: $messages",
            )
        }
    }
}
