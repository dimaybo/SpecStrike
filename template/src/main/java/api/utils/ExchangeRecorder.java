package api.utils;

import com.fasterxml.jackson.databind.ObjectMapper;
import io.restassured.filter.Filter;
import io.restassured.filter.FilterContext;
import io.restassured.response.Response;
import io.restassured.specification.FilterableRequestSpecification;
import io.restassured.specification.FilterableResponseSpecification;
import io.restassured.specification.MultiPartSpecification;

import java.io.File;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Records every HTTP exchange of a test run as one JSON line in {@code target/atg-exchanges.jsonl}
 * (override with {@code -Datg.exchanges=<file>}), tagged with the test that made it. atg reads the file after
 * a run so a person can browse each test's requests and copy them as cURL. Values are recorded as sent;
 * hiding secrets is the reader's job.
 */
public final class ExchangeRecorder implements Filter {

    public static final int MAX_BODY = 20_000;
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final ThreadLocal<String[]> CURRENT = new ThreadLocal<>();
    private static final AtomicLong SEQUENCE = new AtomicLong();
    private static final Object FILE_LOCK = new Object();

    private ExchangeRecorder() {
    }

    private static final ExchangeRecorder INSTANCE = new ExchangeRecorder();

    public static ExchangeRecorder filter() {
        return INSTANCE;
    }

    /** The test (or setup method) running on this thread: {@code pkg.Class#method}, data-provider index, phase. */
    public static void startTest(String test, int invocation, String phase) {
        CURRENT.set(new String[]{test, String.valueOf(invocation), phase});
    }

    public static void endTest() {
        CURRENT.remove();
    }

    public static Path file() {
        return Path.of(System.getProperty("atg.exchanges", "target/atg-exchanges.jsonl"));
    }

    @Override
    public Response filter(FilterableRequestSpecification request, FilterableResponseSpecification responseSpec,
                           FilterContext context) {
        long started = System.nanoTime();
        try {
            Response response = context.next(request, responseSpec);
            write(record(request, response, null, started));
            return response;
        } catch (Throwable error) {  // includes checked ones such as ConnectException, which RestAssured throws unchecked
            write(record(request, null, error.getClass().getSimpleName() + ": " + error.getMessage(), started));
            throw ExchangeRecorder.<RuntimeException>rethrow(error);
        }
    }

    @SuppressWarnings("unchecked")
    private static <E extends Throwable> E rethrow(Throwable error) throws E {
        throw (E) error;
    }

    static Map<String, Object> record(FilterableRequestSpecification request, Response response, String error,
                                      long started) {
        String[] current = CURRENT.get();
        Map<String, Object> line = new LinkedHashMap<>();
        line.put("test", current == null ? null : current[0]);
        line.put("invocation", current == null ? 0 : Integer.parseInt(current[1]));
        line.put("phase", current == null ? "unknown" : current[2]);
        line.put("seq", SEQUENCE.incrementAndGet());
        line.put("method", request.getMethod());
        line.put("url", request.getURI());
        line.put("request_headers", request.getHeaders().asList().stream()
                .map(h -> List.of(h.getName(), h.getValue())).toList());
        line.put("request_body", body(request));
        if (!request.getFormParams().isEmpty()) {
            List<List<String>> form = new ArrayList<>();
            request.getFormParams().forEach((name, value) -> form.add(List.of(name, String.valueOf(value))));
            line.put("request_form", form);
        }
        if (!request.getMultiPartParams().isEmpty()) {
            List<Map<String, String>> parts = new ArrayList<>();
            for (MultiPartSpecification part : request.getMultiPartParams()) {
                Map<String, String> entry = new LinkedHashMap<>();
                entry.put("name", part.getControlName());
                if (part.getContent() instanceof File file) {
                    entry.put("file", file.getAbsolutePath());
                } else {
                    entry.put("value", truncate(String.valueOf(part.getContent())));
                }
                parts.add(entry);
            }
            line.put("request_multipart", parts);
        }
        if (response != null) {
            line.put("status", response.getStatusCode());
            line.put("response_headers", response.getHeaders().asList().stream()
                    .map(h -> List.of(h.getName(), h.getValue())).toList());
            line.put("response_body", truncate(response.asString()));
        }
        line.put("error", error);
        line.put("elapsed_ms", (System.nanoTime() - started) / 1_000_000);
        return line;
    }

    private static String body(FilterableRequestSpecification request) {
        Object body = request.getBody();
        if (body == null) {
            return null;
        }
        if (body instanceof byte[] bytes) {
            return truncate(new String(bytes, StandardCharsets.UTF_8));
        }
        return truncate(body.toString());
    }

    private static String truncate(String text) {
        return text == null || text.length() <= MAX_BODY ? text
                : text.substring(0, MAX_BODY) + "\n...(" + (text.length() - MAX_BODY) + " more characters)";
    }

    private static void write(Map<String, Object> line) {
        try {
            String json = JSON.writeValueAsString(line) + System.lineSeparator();
            Path path = file();
            synchronized (FILE_LOCK) {
                if (path.getParent() != null) {
                    Files.createDirectories(path.getParent());
                }
                Files.writeString(path, json, StandardCharsets.UTF_8, StandardOpenOption.CREATE, StandardOpenOption.APPEND);
            }
        } catch (IOException e) {
            throw new UncheckedIOException("could not record the HTTP exchange", e);
        }
    }
}
