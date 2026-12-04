package api.auth;

import api.config.Config;
import io.restassured.specification.RequestSpecification;
import lombok.RequiredArgsConstructor;

/** Sends {@code role.<role>.apikey} as a header or query parameter named {@code auth.apikey.name}. */
@RequiredArgsConstructor
public class ApiKeyAuthProvider implements AuthProvider {

    private final String name;
    private final String in;

    @Override
    public void authenticate(RequestSpecification request, String role) {
        String key = Config.getCredential("role." + role + ".apikey");
        if ("query".equals(in)) {
            request.queryParam(name, key);
        } else {
            request.header(name, key);
        }
    }
}
