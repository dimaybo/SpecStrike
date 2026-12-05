package api.core;

import api.auth.BearerTokenAuthProvider;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import io.restassured.RestAssured;
import io.restassured.specification.RequestSpecification;
import org.testng.annotations.AfterClass;
import org.testng.annotations.BeforeClass;
import org.testng.annotations.BeforeMethod;
import org.testng.annotations.Test;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.Base64;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.atomic.AtomicInteger;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/** Core test of the template, run from template/ with -Dsuite=src/test/resources/testng/core-suite.xml. */
public class BearerTokenAuthProviderTest {

    private static final Instant T0 = Instant.parse("2026-01-01T00:00:00Z");
    private static final Map<String, String> CREDENTIALS = Map.of(
            "role.admin.username", "ada", "role.admin.password", "pw-a",
            "role.viewer.username", "vic", "role.viewer.password", "pw-v",
            "role.admin.token", "fixed-admin-token");

    private HttpServer server;
    private String baseUrl;
    private final AtomicInteger logins = new AtomicInteger();
    private final List<String> loginUsers = new CopyOnWriteArrayList<>();
    private final List<String> authorizations = new CopyOnWriteArrayList<>();
    private volatile long jwtExpiry;
    private Instant now;

    @BeforeClass
    public void startServer() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/auth/login", exchange -> {
            String user = formOrJsonValue(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8), "username");
            int n = logins.incrementAndGet();
            loginUsers.add(user);
            if ("bad".equals(user)) {
                respond(exchange, 401, "{\"error\":\"wrong password\"}");
                return;
            }
            String token = jwtExpiry > 0 ? jwt(user + "-" + n, jwtExpiry) : user + "-" + n;
            respond(exchange, 200, "{\"data\":{\"accessToken\":\"" + token + "\"}}");
        });
        server.createContext("/plain-login", exchange -> {
            String user = formOrJsonValue(exchange.getRequestURI().getQuery(), "username");
            loginUsers.add(user);
            respond(exchange, 200, "\"plain-" + logins.incrementAndGet() + "\"");
        });
        server.createContext("/header-login", exchange -> {
            String user = formOrJsonValue(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8), "username");
            loginUsers.add(user);
            exchange.getResponseHeaders().add("X-Auth-Token", "header-" + logins.incrementAndGet());
            respond(exchange, 200, "{}");
        });
        server.createContext("/me", exchange -> {
            authorizations.add(exchange.getRequestHeaders().getFirst("Authorization"));
            respond(exchange, 200, "{}");
        });
        server.start();
        baseUrl = "http://127.0.0.1:" + server.getAddress().getPort();
    }

    @AfterClass(alwaysRun = true)
    public void stopServer() {
        server.stop(0);
    }

    @BeforeMethod
    public void reset() {
        logins.set(0);
        loginUsers.clear();
        authorizations.clear();
        jwtExpiry = 0;
        now = T0;
    }

    @Test
    public void reusableTokenLogsInOncePerRole() {
        BearerTokenAuthProvider provider = provider("reusable", jsonLogin(null));

        callMe(provider, "admin");
        callMe(provider, "admin");
        callMe(provider, "viewer");

        assertThat(loginUsers).containsExactly("ada", "vic");
        assertThat(authorizations).containsExactly("Bearer ada-1", "Bearer ada-1", "Bearer vic-2");
    }

    @Test
    public void reusableJwtIsRefreshedThirtySecondsBeforeItExpires() {
        jwtExpiry = T0.plusSeconds(3600).getEpochSecond();
        BearerTokenAuthProvider provider = provider("reusable", jsonLogin(null));

        callMe(provider, "admin");
        now = T0.plusSeconds(3600 - 31);
        callMe(provider, "admin");
        now = T0.plusSeconds(3600 - 30);
        callMe(provider, "admin");

        assertThat(logins.get()).isEqualTo(2);
    }

    @Test
    public void opaqueReusableTokenIsRefreshedByTtl() {
        BearerTokenAuthProvider provider = provider("reusable", jsonLogin(Duration.ofSeconds(60)));

        callMe(provider, "admin");
        now = T0.plusSeconds(29);
        callMe(provider, "admin");
        now = T0.plusSeconds(30);
        callMe(provider, "admin");

        assertThat(authorizations).containsExactly("Bearer ada-1", "Bearer ada-1", "Bearer ada-2");
    }

    @Test
    public void perCallTokenLogsInForEveryRequest() {
        BearerTokenAuthProvider provider = provider("per-call", jsonLogin(null));

        callMe(provider, "admin");
        callMe(provider, "admin");

        assertThat(authorizations).containsExactly("Bearer ada-1", "Bearer ada-2");
    }

    @Test
    public void staticTokenComesFromTheRolesCredentials() {
        callMe(provider("static", null), "admin");

        assertThat(logins.get()).isZero();
        assertThat(authorizations).containsExactly("Bearer fixed-admin-token");
    }

    @Test
    public void tokenCanBeTheWholeBodyOfAQueryLoginOrAResponseHeader() {
        BearerTokenAuthProvider plain = provider("per-call", new BearerTokenAuthProvider.Login(
                baseUrl, "GET", "/plain-login", "query", "username", "password", "", null));
        BearerTokenAuthProvider header = provider("per-call", new BearerTokenAuthProvider.Login(
                baseUrl, "POST", "/header-login", "form", "username", "password", "header:X-Auth-Token", null));

        callMe(plain, "admin");
        callMe(header, "viewer");

        assertThat(loginUsers).containsExactly("ada", "vic");
        assertThat(authorizations).containsExactly("Bearer plain-1", "Bearer header-2");
    }

    @Test
    public void rejectedLoginFailsWithTheStatusAndBody() {
        Map<String, String> bad = Map.of("role.admin.username", "bad", "role.admin.password", "x");
        BearerTokenAuthProvider provider = new BearerTokenAuthProvider("reusable", jsonLogin(null), bad::get, () -> now);

        assertThatThrownBy(() -> callMe(provider, "admin"))
                .isInstanceOf(IllegalStateException.class)
                .hasMessageContaining("401")
                .hasMessageContaining("wrong password");
    }

    // --- helpers -----------------------------------------------------------------------

    private BearerTokenAuthProvider provider(String mode, BearerTokenAuthProvider.Login login) {
        return new BearerTokenAuthProvider(mode, login, CREDENTIALS::get, () -> now);
    }

    private BearerTokenAuthProvider.Login jsonLogin(Duration ttl) {
        return new BearerTokenAuthProvider.Login(baseUrl, "POST", "/auth/login", "json",
                "username", "password", "data.accessToken", ttl);
    }

    private void callMe(BearerTokenAuthProvider provider, String role) {
        RequestSpecification request = RestAssured.given().baseUri(baseUrl);
        provider.authenticate(request, role);
        assertThat(request.get("/me").statusCode()).isEqualTo(200);
    }

    private static String jwt(String subject, long exp) {
        Base64.Encoder encoder = Base64.getUrlEncoder().withoutPadding();
        String header = encoder.encodeToString("{\"alg\":\"none\"}".getBytes(StandardCharsets.UTF_8));
        String payload = encoder.encodeToString(("{\"sub\":\"" + subject + "\",\"exp\":" + exp + "}")
                .getBytes(StandardCharsets.UTF_8));
        return header + "." + payload + ".sig";
    }

    /** Reads {@code name} from a JSON object, form body or query string; good enough for the stub. */
    private static String formOrJsonValue(String text, String name) {
        if (text == null) {
            return null;
        }
        if (text.trim().startsWith("{")) {
            int key = text.indexOf("\"" + name + "\"");
            int start = text.indexOf('"', text.indexOf(':', key) + 1) + 1;
            return text.substring(start, text.indexOf('"', start));
        }
        for (String pair : text.split("&")) {
            String[] kv = pair.split("=", 2);
            if (kv[0].equals(name)) {
                return URLDecoder.decode(kv[1], StandardCharsets.UTF_8);
            }
        }
        return null;
    }

    private static void respond(HttpExchange exchange, int status, String body) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().add("Content-Type", "application/json");
        exchange.sendResponseHeaders(status, bytes.length);
        exchange.getResponseBody().write(bytes);
        exchange.close();
    }
}
