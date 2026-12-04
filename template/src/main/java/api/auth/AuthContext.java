package api.auth;

import api.config.Config;
import lombok.experimental.UtilityClass;

/**
 * The role the current thread sends requests as. Tests switch it with
 * {@link #asUser(String)} / {@link #asAnonymous()}; {@code BaseApiTest} resets it after every test method.
 * The default is {@code auth.default.role}, or anonymous when that is not set.
 */
@UtilityClass
public class AuthContext {

    private static final ThreadLocal<String> role = new ThreadLocal<>();
    private static final ThreadLocal<Boolean> anonymous = new ThreadLocal<>();

    public static void asUser(String roleName) {
        role.set(roleName);
        anonymous.set(false);
    }

    public static void asAnonymous() {
        role.remove();
        anonymous.set(true);
    }

    public static void reset() {
        role.remove();
        anonymous.remove();
    }

    /** The role to authenticate as, or {@code null} for an anonymous request. */
    public static String currentRole() {
        if (Boolean.TRUE.equals(anonymous.get())) {
            return null;
        }
        String explicit = role.get();
        return explicit != null ? explicit : Config.get("auth.default.role", null);
    }
}
