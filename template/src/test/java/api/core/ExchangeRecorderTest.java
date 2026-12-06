package api.core;

import api.client.ApiClient;
import api.utils.ExchangeRecorder;
import api.utils.enums.http.RequestMethod;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import io.restassured.RestAssured;
import org.testng.annotations.AfterClass;
import org.testng.annotations.BeforeClass;
import org.testng.annotations.BeforeMethod;
import org.testng.annotations.Test;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/** Core test of the template, run from template/ with -Dsuite=src/test/resources/testng/core-suite.xml. */
public class ExchangeRecorderTest {

    private static final ObjectMapper JSON = new ObjectMapper();
    private HttpServer server;
    private Path file;
    private String previousBase;

    @BeforeClass
    public void startServer() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/pets", exchange -> {
            byte[] body = "{\"id\":7,\"name\":\"Rex\"}".getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(201, body.length);
            exchange.getResponseBody().write(body);
            exchange.close();
        });
        server.start();
        previousBase = RestAssured.baseURI;
        RestAssured.baseURI = "http://127.0.0.1:" + server.getAddress().getPort();
        file = Files.createTempFile("atg-exchanges", ".jsonl");
        System.setProperty("atg.exchanges", file.toString());
    }

    @AfterClass(alwaysRun = true)
    public void stopServer() {
        server.stop(0);
        RestAssured.baseURI = previousBase;
        System.clearProperty("atg.exchanges");
    }

    @BeforeMethod
    public void emptyFile() throws IOException {
        Files.writeString(file, "");
    }

    private List<JsonNode> lines() throws IOException {
        return Files.readAllLines(file).stream().filter(l -> !l.isBlank()).map(l -> {
            try {
                return JSON.readTree(l);
            } catch (IOException e) {
                throw new IllegalStateException(e);
            }
        }).toList();
    }

    @Test
    public void recordsTheRequestAndResponseOfTheRunningTest() throws IOException {
        ExchangeRecorder.startTest("api.tests.pets.PetsTest#createPet", 2, "test");
        try {
            ApiClient.sendRequest(RequestMethod.POST, "/pets", Map.of("dryRun", "true"), Map.of("name", "Rex"));
        } finally {
            ExchangeRecorder.endTest();
        }

        JsonNode line = lines().get(0);
        assertThat(line.get("test").asText()).isEqualTo("api.tests.pets.PetsTest#createPet");
        assertThat(line.get("invocation").asInt()).isEqualTo(2);
        assertThat(line.get("phase").asText()).isEqualTo("test");
        assertThat(line.get("method").asText()).isEqualTo("POST");
        assertThat(line.get("url").asText()).endsWith("/pets?dryRun=true");
        assertThat(line.get("request_body").asText()).contains("\"name\"").contains("Rex");
        assertThat(line.get("request_headers").toString()).contains("Content-Type");
        assertThat(line.get("status").asInt()).isEqualTo(201);
        assertThat(line.get("response_body").asText()).isEqualTo("{\"id\":7,\"name\":\"Rex\"}");
        assertThat(line.get("error").isNull()).isTrue();
    }

    @Test
    public void recordsFormFields() throws IOException {
        ApiClient.sendFormRequest(RequestMethod.POST, "/pets", null, Map.of("name", "Rex"));

        JsonNode line = lines().get(0);
        assertThat(line.get("request_form").toString()).isEqualTo("[[\"name\",\"Rex\"]]");
        assertThat(line.get("test").isNull()).isTrue();
    }

    @Test
    public void recordsARequestThatGotNoResponse() throws IOException {
        int closedPort;
        try (ServerSocket socket = new ServerSocket(0)) {
            closedPort = socket.getLocalPort();
        }
        String base = RestAssured.baseURI;
        RestAssured.baseURI = "http://127.0.0.1:" + closedPort;
        try {
            assertThatThrownBy(() -> ApiClient.sendRequest(RequestMethod.GET, "/pets", null, null));
        } finally {
            RestAssured.baseURI = base;
        }

        JsonNode line = lines().get(0);
        assertThat(line.get("error").asText()).contains("Connect");
        assertThat(line.has("status")).isFalse();
    }
}
