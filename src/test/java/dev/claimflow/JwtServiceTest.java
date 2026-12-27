package dev.claimflow;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.nio.charset.StandardCharsets;
import java.util.Base64;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;

/** The rejection paths every protected route depends on; the integration tests only send valid tokens. */
class JwtServiceTest {
    private static final Base64.Encoder ENCODER = Base64.getUrlEncoder().withoutPadding();
    private final JwtService jwt = new JwtService(new ObjectMapper(), "unit-test-secret", 3600);

    private static String segment(String json) {
        return ENCODER.encodeToString(json.getBytes(StandardCharsets.UTF_8));
    }

    private static String rejection(JwtService service, String token) {
        return assertThrows(IllegalArgumentException.class, () -> service.verify(token)).getMessage();
    }

    @Test
    void issuedTokenVerifiesToItsIdentity() {
        assertEquals(new JwtService.Identity("employee", "EMPLOYEE"), jwt.verify(jwt.issue("employee", "EMPLOYEE")));
    }

    @Test
    void editedPayloadOrForeignSecretIsRejected() {
        String[] parts = jwt.issue("employee", "EMPLOYEE").split("\\.");
        String promoted = parts[0] + "." + segment("{\"sub\":\"employee\",\"role\":\"MANAGER\",\"exp\":4102444800}")
            + "." + parts[2];
        assertEquals("Invalid token signature", rejection(jwt, promoted));
        JwtService other = new JwtService(new ObjectMapper(), "another-secret", 3600);
        assertEquals("Invalid token signature", rejection(jwt, other.issue("manager", "MANAGER")));
    }

    @Test
    void correctlySignedTokenWithAnotherAlgorithmIsRejected() throws Exception {
        String unsigned = segment("{\"alg\":\"none\",\"typ\":\"JWT\"}") + "."
            + segment("{\"sub\":\"manager\",\"role\":\"MANAGER\",\"exp\":4102444800}");
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec("unit-test-secret".getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        String token = unsigned + "." + ENCODER.encodeToString(mac.doFinal(unsigned.getBytes(StandardCharsets.UTF_8)));
        assertEquals("Unexpected algorithm", rejection(jwt, token));
    }

    @Test
    void expiredMalformedOrUnknownRoleTokensAreRejected() {
        JwtService expired = new JwtService(new ObjectMapper(), "unit-test-secret", -1);
        assertEquals("Expired token", rejection(jwt, expired.issue("employee", "EMPLOYEE")));
        assertEquals("Invalid token identity", rejection(jwt, jwt.issue("employee", "ADMIN")));
        assertEquals("Invalid token identity", rejection(jwt, jwt.issue(" ", "EMPLOYEE")));
        assertEquals("Malformed token", rejection(jwt, "only.two"));
        assertEquals("Malformed token", rejection(jwt, "a.b.c.d"));
        rejection(jwt, "not base64!.x.y");
    }
}
