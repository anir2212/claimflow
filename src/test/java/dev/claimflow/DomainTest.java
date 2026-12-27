package dev.claimflow;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.time.LocalDate;

import org.junit.jupiter.api.Test;

class DomainTest {
    @Test
    void transitionGraphRejectsSkippingAndTerminalMoves() {
        Claim claim = new Claim("e1", "other", 100, null, null, null, "k1");
        assertThrows(IllegalStateException.class, () -> claim.move(ClaimState.APPROVED));
        claim.move(ClaimState.SUBMITTED);
        claim.move(ClaimState.EXTRACTED);
        claim.move(ClaimState.IN_REVIEW);
        claim.move(ClaimState.REJECTED);
        assertThrows(IllegalStateException.class, () -> claim.move(ClaimState.PAID));
    }

    @Test
    void parserChecksAmountAndPolicyIsDeterministic() {
        ReceiptParser.Parsed parsed = new ReceiptParser().parse(
            "Merchant: Cafe\nDate: 2026-10-02\nTotal: SGD 12.50");
        assertEquals(1250, parsed.cents());
        assertEquals(LocalDate.of(2026, 10, 2), parsed.date());
        assertThrows(IllegalArgumentException.class, () -> new ReceiptParser().parse("Total: $12.50"));
        assertThrows(IllegalArgumentException.class, () -> new ReceiptParser().parse(
            "Merchant: Cafe\nDate: 2026-02-30\nTotal: SGD 12.50"));
        Claim meal = new Claim("e1", "meal", 7000, parsed.merchant(), parsed.date(), parsed.hash(), "k2");
        assertFalse(new PolicyService().review(meal, null, false).eligible());
        assertTrue(new PolicyService().answer("taxi after 10pm").citations().contains("P-3"));
        Claim taxi = new Claim("e1", "taxi", 2000, parsed.merchant(), parsed.date(), parsed.hash(), "k3");
        assertThrows(IllegalArgumentException.class, () -> new PolicyService().review(taxi, "later", false));
        assertTrue(new PolicyService().review(taxi, "22:01", false).eligible());
    }

    @Test
    void totalTooLargeForCentsIsAnInvalidReceiptRatherThanAServerFault() {
        // 92233720368547758.08 SGD is one cent past Long.MAX_VALUE cents.
        IllegalArgumentException overflow = assertThrows(IllegalArgumentException.class, () ->
            new ReceiptParser().parse("Merchant: Cafe\nDate: 2026-10-02\nTotal: SGD 92233720368547758.08"));
        assertEquals("Receipt total is too large", overflow.getMessage());
        assertThrows(IllegalArgumentException.class, () -> new ReceiptParser().parse(
            "Merchant: Cafe\nDate: 2026-10-02\nTotal: SGD 99999999999999999999.00"));
    }

    @Test
    void blankMerchantLineNeedsHumanCheckInsteadOfTakingTheNextLine() {
        // OCR text keeps "Merchant:" with nothing after it when the name was not read, and
        // normalization removes the blank lines that might have followed it.
        for (String text : new String[] {
                "Merchant:\nDate: 2026-10-02\nTotal: SGD 12.50",
                "Merchant:   \nDate: 2026-10-02\nTotal: SGD 12.50",
                ReceiptImageValidator.normalizeText("Merchant:\n\n\nTotal: SGD 12.50\nDate: 2026-10-02")}) {
            assertThrows(IllegalArgumentException.class, () -> new ReceiptParser().parse(text), text);
        }
        ReceiptParser.Parsed spaced = new ReceiptParser().parse(
            "Merchant: \t Cafe One \t\r\nDate: 2026-10-02\r\nTotal: SGD 12.50\r\n");
        assertEquals("Cafe One", spaced.merchant());
        assertEquals(1250, spaced.cents());
    }
}
