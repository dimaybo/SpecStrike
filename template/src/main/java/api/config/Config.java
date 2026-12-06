package api.config;

import lombok.experimental.UtilityClass;

import java.io.IOException;
import java.io.InputStream;
import java.util.Map;
import java.util.Properties;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Reads {@code <env>.properties} (base URL, auth settings) and
 * {@code credentials-<env>.properties} (per-role credentials) from the test classpath.
 * The environment comes from {@code -Denv=...}, defaulting to {@code qa}.
 */
@UtilityClass
public final class Config {

    private static final String DEFAULT_ENVIRONMENT = "qa";
    private static final Pattern PLACEHOLDER = Pattern.compile("\\$\\{([A-Za-z_][A-Za-z0-9_]*)}");
    private static final Properties properties = load(getEnvironment() + ".properties", true);
    private static final Properties credentials = load("credentials-" + getEnvironment() + ".properties", false);

    public static String getEnvironment() {
        return System.getProperty("env", DEFAULT_ENVIRONMENT).toLowerCase();
    }

    public static String getBaseUrl() {
        String systemBaseUrl = System.getProperty("baseUrl");
        if (systemBaseUrl != null && !systemBaseUrl.isBlank()) {
            return systemBaseUrl;
        }
        return getRequired("base.url");
    }

    /** Value from {@code <env>.properties}, or {@code defaultValue} when absent or blank. */
    public static String get(String key, String defaultValue) {
        String value = properties.getProperty(key);
        return value == null || value.isBlank() ? defaultValue : value.trim();
    }

    public static String getRequired(String key) {
        String value = get(key, null);
        if (value == null) {
            throw new IllegalStateException("Property '" + key + "' is not configured in " + getEnvironment() + ".properties");
        }
        return value;
    }

    /**
     * Value from {@code credentials-<env>.properties}, e.g. {@code role.admin.password}.
     * A {@code ${NAME}} in the value is read from the environment variable NAME, so secrets can come from CI.
     */
    public static String getCredential(String key) {
        String value = credentials.getProperty(key);
        if (value == null || value.isBlank()) {
            throw new IllegalStateException("Credential '" + key + "' is not configured in credentials-" + getEnvironment() + ".properties");
        }
        return expand(key, value.trim(), System.getenv());
    }

    /** {@code value} with every {@code ${NAME}} replaced from {@code environment}. */
    public static String expand(String key, String value, Map<String, String> environment) {
        Matcher matcher = PLACEHOLDER.matcher(value);
        StringBuilder result = new StringBuilder();
        while (matcher.find()) {
            String replacement = environment.get(matcher.group(1));
            if (replacement == null) {
                throw new IllegalStateException("Credential '" + key + "' needs the environment variable "
                        + matcher.group(1) + ", which is not set");
            }
            matcher.appendReplacement(result, Matcher.quoteReplacement(replacement));
        }
        matcher.appendTail(result);
        return result.toString();
    }

    public static Properties getCredentials() {
        return credentials;
    }

    private static Properties load(String fileName, boolean required) {
        Properties result = new Properties();
        try (InputStream inputStream = Config.class.getClassLoader().getResourceAsStream(fileName)) {
            if (inputStream == null) {
                if (required) {
                    throw new IllegalStateException("Configuration file not found: " + fileName);
                }
                return result;
            }
            result.load(inputStream);
        } catch (IOException e) {
            throw new IllegalStateException("Failed to load configuration file: " + fileName, e);
        }
        return result;
    }
}
