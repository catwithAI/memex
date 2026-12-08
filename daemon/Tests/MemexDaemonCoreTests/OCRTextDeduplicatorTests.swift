import Foundation
import Testing

@testable import MemexDaemonCore

@Suite struct OCRTextDeduplicatorTests {
    @Test func firstScreenEmitsEveryLine() {
        let deduplicator = OCRTextDeduplicator()
        let lines = deduplicator.newLines(
            app: "com.electron.lark",
            windowTitle: "产品讨论",
            rawText: "Alice: hello\nBob: hi there"
        )
        #expect(lines == ["Alice: hello", "Bob: hi there"])
    }

    @Test func repeatedIdenticalScreenEmitsNothing() {
        let deduplicator = OCRTextDeduplicator()
        let text = "Alice: hello\nBob: hi there"

        #expect(deduplicator.newLines(app: "app", windowTitle: "chat", rawText: text).count == 2)
        #expect(deduplicator.newLines(app: "app", windowTitle: "chat", rawText: text).isEmpty)
        #expect(deduplicator.newLines(app: "app", windowTitle: "chat", rawText: text).isEmpty)
    }

    @Test func scrollingChatOnlyEmitsTheNewMessage() {
        let deduplicator = OCRTextDeduplicator()

        let first = deduplicator.newLines(
            app: "com.tinyspeck.slackmacgap",
            windowTitle: "engineering",
            rawText: """
            Alice: deploy is green
            Bob: nice work
            Carol: shipping tomorrow
            """
        )
        #expect(first.count == 3)

        // One message added, top message scrolled off.
        let second = deduplicator.newLines(
            app: "com.tinyspeck.slackmacgap",
            windowTitle: "engineering",
            rawText: """
            Bob: nice work
            Carol: shipping tomorrow
            Dave: I will write the notes
            """
        )
        #expect(second == ["Dave: I will write the notes"])

        // Same screen again: nothing new.
        let third = deduplicator.newLines(
            app: "com.tinyspeck.slackmacgap",
            windowTitle: "engineering",
            rawText: """
            Bob: nice work
            Carol: shipping tomorrow
            Dave: I will write the notes
            """
        )
        #expect(third.isEmpty)
    }

    @Test func repeatedIdenticalMessagesRespectOccurrenceCount() {
        let deduplicator = OCRTextDeduplicator()

        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "ok\nok")
                == ["ok", "ok"]
        )
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "ok\nok\nok")
                == ["ok"]
        )
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "ok\nok\nok")
                .isEmpty
        )
    }

    @Test func windowsAreIsolated() {
        let deduplicator = OCRTextDeduplicator()

        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat A", rawText: "same line")
                == ["same line"]
        )
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat B", rawText: "same line")
                == ["same line"]
        )
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat A", rawText: "same line")
                .isEmpty
        )
        #expect(
            deduplicator.newLines(app: "other app", windowTitle: "chat A", rawText: "same line")
                == ["same line"]
        )
    }

    @Test func whitespaceIsNormalized() {
        let deduplicator = OCRTextDeduplicator()

        let first = deduplicator.newLines(
            app: "app",
            windowTitle: "chat",
            rawText: "  Alice:   hello   world  \t\n   "
        )
        #expect(first == ["Alice: hello world"])
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "Alice: hello world")
                .isEmpty
        )
    }

    @Test func emptyAndPunctuationOnlyTextIsSkipped() {
        let deduplicator = OCRTextDeduplicator()
        let lines = deduplicator.newLines(
            app: "app",
            windowTitle: "chat",
            rawText: "\n\n   \n— — —\n|||\n...\n"
        )
        #expect(lines.isEmpty)
        #expect(deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "").isEmpty)
    }

    @Test func resetForgetsOneWindow() {
        let deduplicator = OCRTextDeduplicator()

        _ = deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "hello")
        deduplicator.reset(app: "app", windowTitle: "chat")
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "hello")
                == ["hello"]
        )

        deduplicator.resetAll()
        #expect(
            deduplicator.newLines(app: "app", windowTitle: "chat", rawText: "hello")
                == ["hello"]
        )
    }
}