package api.auth;

import api.config.Config;
import io.restassured.specification.RequestSpecification;

import java.nio.charset.StandardCharsets;
import java.util.Base64;

/**
 * Sends {@code role.<role>.username} / {@code role.<role>.password} as HTTP Basic auth. The header is set
 * directly (the same bytes as preemptive basic auth) so request filters, such as the exchange recorder, see it.
 */
public class BasicAuthProvider implements AuthProvider {

    @Override
    public void authenticate(RequestSpecification request, String role) {
        String pair = Config.getCredential("role." + role + ".username") + ":"
                + Config.getCredential("role." + role + ".password");
        request.header("Authorization", "Basic " + Base64.getEncoder().encodeToString(pair.getBytes(StandardCharsets.UTF_8)));
    }
}
