package api.auth;

import api.config.Config;
import io.restassured.specification.RequestSpecification;

/** Sends {@code role.<role>.username} / {@code role.<role>.password} as HTTP Basic auth. */
public class BasicAuthProvider implements AuthProvider {

    @Override
    public void authenticate(RequestSpecification request, String role) {
        request.auth().preemptive().basic(
                Config.getCredential("role." + role + ".username"),
                Config.getCredential("role." + role + ".password"));
    }
}
