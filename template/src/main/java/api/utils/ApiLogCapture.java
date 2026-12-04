package api.utils;

import lombok.experimental.UtilityClass;
import org.apache.commons.io.output.WriterOutputStream;

import java.io.PrintStream;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.List;

import static java.lang.String.format;

@UtilityClass
public class ApiLogCapture {
    private static final ThreadLocal<StringWriter> requestWriter = new ThreadLocal<>();
    private static final ThreadLocal<StringWriter> responseWriter = new ThreadLocal<>();

    private static final ThreadLocal<PrintStream> requestCapture = new ThreadLocal<>();
    private static final ThreadLocal<PrintStream> responseCapture = new ThreadLocal<>();

    private static final boolean LOG_ALL = Boolean.getBoolean("restAssured.logAll");

    public static void startCapture() {
        requestWriter.set(new StringWriter());
        requestCapture.set(getPrintStream(requestWriter.get()));
        responseWriter.set(new StringWriter());
        responseCapture.set(getPrintStream(responseWriter.get()));
    }

    public static PrintStream getRequestCapture() {
        return requestCapture.get();
    }

    public static PrintStream getResponseCapture() {
        return responseCapture.get();
    }

    private static String getRequest() {
        return format("REQUEST:%n%n%s%n%n", requestWriter.get().toString());
    }

    private static String getResponse() {
        String response = responseWriter.get().toString();
        List<String> responseRows = Arrays.asList(response.split("\n"));
        boolean isShortened = false;
        if (responseRows.size() > 100) {
            isShortened = true;
            response = String.join(System.lineSeparator(), responseRows.subList(0, 100));
        }

        return format("RESPONSE%s:%n%n%s%n%n", isShortened ? " (...first 100 rows...)" : "", response);
    }

    public static String getRequestAndResponse() {
        return getRequest() + getResponse();
    }

    public static boolean isLogAllEnabled() {
        return LOG_ALL;
    }

    private static PrintStream getPrintStream(StringWriter writer) {
        return new PrintStream(
                new WriterOutputStream(writer, StandardCharsets.UTF_8),
                true
        );
    }
}
