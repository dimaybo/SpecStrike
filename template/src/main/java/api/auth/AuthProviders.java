package api.auth;

import api.config.Config;
import lombok.experimental.UtilityClass;

import java.time.Duration;
import java.time.Instant;

/**
 * Builds the {@link AuthProvider} named by {@code auth.type}:
 * {@code none} (default), {@code apiKey}, {@code basic}, {@code bearer}.
 */
@UtilityClass
public class AuthProviders {

    private static volatile AuthProvider instance;

    public static AuthProvider get() {
        if (instance == null) {
            synchronized (AuthProviders.class) {
                if (instance == null) {
                    instance = create(Config.get("auth.type", "none"));
                }
            }
        }
        return instance;
    }

    private static AuthProvider create(String type) {
        return switch (type) {
            case "none" -> (request, role) -> { };
            case "apiKey" -> new ApiKeyAuthProvider(
                    Config.getRequired("auth.apikey.name"),
                    Config.get("auth.apikey.in", "header"));
            case "basic" -> new BasicAuthProvider();
            case "bearer" -> bearer();
            default -> throw new IllegalStateException("Unsupported auth.type: " + type);
        };
    }

    private static AuthProvider bearer() {
        String mode = Config.get("auth.token.mode", "reusable");
        BearerTokenAuthProvider.Login login = null;
        if (!mode.equals("static")) {
            String ttl = Config.get("auth.token.ttl.seconds", null);
            login = new BearerTokenAuthProvider.Login(
                    Config.getBaseUrl(),
                    Config.get("auth.token.method", "POST"),
                    Config.getRequired("auth.token.path"),
                    Config.get("auth.token.body", "json"),
                    Config.get("auth.token.username.field", "username"),
                    Config.get("auth.token.password.field", "password"),
                    Config.get("auth.token.field", ""),
                    ttl == null ? null : Duration.ofSeconds(Long.parseLong(ttl)));
        }
        return new BearerTokenAuthProvider(mode, login, Config::getCredential, Instant::now);
    }
}
