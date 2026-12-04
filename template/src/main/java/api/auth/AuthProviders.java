package api.auth;

import api.config.Config;
import lombok.experimental.UtilityClass;

/**
 * Builds the {@link AuthProvider} named by {@code auth.type}:
 * {@code none} (default), {@code apiKey}, {@code basic}.
 * Token-based providers (reusable and per-call) are added together with auth detection in {@code tool init}.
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
            default -> throw new IllegalStateException("Unsupported auth.type: " + type);
        };
    }
}
