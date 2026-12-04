package api.auth;

import io.restassured.specification.RequestSpecification;

/**
 * Adds credentials for a role to an outgoing request.
 * Selected by {@code auth.type} in {@code <env>.properties}; see {@link AuthProviders}.
 */
public interface AuthProvider {

    void authenticate(RequestSpecification request, String role);
}
