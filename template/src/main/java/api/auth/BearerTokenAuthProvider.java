package api.auth;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.restassured.RestAssured;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import io.restassured.specification.RequestSpecification;

import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.Base64;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.Function;
import java.util.function.Supplier;

/**
 * Sends {@code Authorization: Bearer <token>} for a role. Modes ({@code auth.token.mode}):
 * <ul>
 *   <li>{@code static}: the fixed token {@code role.<role>.token};</li>
 *   <li>{@code reusable}: logs in once per role and reuses the token until shortly before it expires
 *       (JWT {@code exp}, else {@code auth.token.ttl.seconds}, else never);</li>
 *   <li>{@code per-call}: logs in before every request.</li>
 * </ul>
 * A rejected token is never retried: a 401 reaches the test as it is.
 */
public class BearerTokenAuthProvider implements AuthProvider {

    /** Refresh this long before the token expires, so a request never carries a token that expires in flight. */
    static final Duration EXPIRY_MARGIN = Duration.ofSeconds(30);
    private static final ObjectMapper JSON = new ObjectMapper();

    /** Login settings from {@code auth.token.*}; {@code tokenField} is a dotted JSON path, {@code header:<Name>} or empty for the whole body. */
    public record Login(String baseUrl, String method, String path, String body,
                        String usernameField, String passwordField, String tokenField, Duration ttl) {
    }

    private record CachedToken(String value, Instant refreshAt) {
    }

    private final String mode;
    private final Login login;
    private final Function<String, String> credential;
    private final Supplier<Instant> clock;
    private final Map<String, CachedToken> cache = new ConcurrentHashMap<>();

    /**
     * @param credential looks up {@code role.<role>.<name>} keys, e.g. {@code role.admin.password}
     * @param login      null for {@code static} mode
     */
    public BearerTokenAuthProvider(String mode, Login login, Function<String, String> credential, Supplier<Instant> clock) {
        if (!mode.equals("static") && !mode.equals("reusable") && !mode.equals("per-call")) {
            throw new IllegalStateException("Unsupported auth.token.mode: " + mode);
        }
        if (!mode.equals("static") && login == null) {
            throw new IllegalStateException("auth.token.mode=" + mode + " needs auth.token.path");
        }
        this.mode = mode;
        this.login = login;
        this.credential = credential;
        this.clock = clock;
    }

    @Override
    public void authenticate(RequestSpecification request, String role) {
        request.header("Authorization", "Bearer " + token(role));
    }

    private String token(String role) {
        return switch (mode) {
            case "static" -> credential.apply("role." + role + ".token");
            case "per-call" -> logIn(role);
            default -> reusableToken(role);
        };
    }

    private String reusableToken(String role) {
        CachedToken cached = cache.get(role);
        if (cached != null && clock.get().isBefore(cached.refreshAt())) {
            return cached.value();
        }
        synchronized (cache) {
            cached = cache.get(role);
            if (cached == null || !clock.get().isBefore(cached.refreshAt())) {
                String token = logIn(role);
                cached = new CachedToken(token, refreshAt(token));
                cache.put(role, cached);
            }
            return cached.value();
        }
    }

    private Instant refreshAt(String token) {
        Instant expiresAt = jwtExpiry(token);
        if (expiresAt == null && login.ttl() != null) {
            expiresAt = clock.get().plus(login.ttl());
        }
        return expiresAt == null ? Instant.MAX : expiresAt.minus(EXPIRY_MARGIN);
    }

    private String logIn(String role) {
        Map<String, String> fields = Map.of(
                login.usernameField(), credential.apply("role." + role + ".username"),
                login.passwordField(), credential.apply("role." + role + ".password"));
        RequestSpecification request = RestAssured.given().baseUri(login.baseUrl()).accept(ContentType.JSON);
        switch (login.body()) {
            case "query" -> request.queryParams(fields);
            case "form" -> request.contentType(ContentType.URLENC).formParams(fields);
            default -> request.contentType(ContentType.JSON).body(fields);
        }
        Response response = request.request(login.method(), login.path());
        if (response.statusCode() < 200 || response.statusCode() >= 300) {
            throw new IllegalStateException("Login as '" + role + "' at " + login.method() + " " + login.path()
                    + " answered " + response.statusCode() + ": " + response.asString());
        }
        String token = extract(response);
        if (token == null || token.isBlank()) {
            throw new IllegalStateException("Login as '" + role + "' returned no token in '" + login.tokenField()
                    + "': " + response.asString());
        }
        return token;
    }

    private String extract(Response response) {
        String field = login.tokenField() == null ? "" : login.tokenField();
        if (field.startsWith("header:")) {
            return response.header(field.substring("header:".length()));
        }
        String body = response.asString().trim();
        if (field.isEmpty()) {
            return body.replaceAll("^\"|\"$", "");
        }
        try {
            JsonNode node = JSON.readTree(body);
            for (String part : field.split("\\.")) {
                node = node == null ? null : node.get(part);
            }
            return node == null || node.isNull() ? null : node.asText();
        } catch (Exception e) {
            return null;
        }
    }

    /** The {@code exp} claim of a JWT, or null for opaque tokens. */
    static Instant jwtExpiry(String token) {
        String[] parts = token.split("\\.");
        if (parts.length != 3) {
            return null;
        }
        try {
            byte[] payload = Base64.getUrlDecoder().decode(parts[1]);
            JsonNode exp = JSON.readTree(new String(payload, StandardCharsets.UTF_8)).get("exp");
            return exp != null && exp.canConvertToLong() ? Instant.ofEpochSecond(exp.asLong()) : null;
        } catch (Exception e) {
            return null;
        }
    }
}
