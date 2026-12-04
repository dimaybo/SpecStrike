package api.utils;

import lombok.experimental.UtilityClass;

import java.io.File;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.OffsetDateTime;
import java.time.format.DateTimeFormatter;
import java.util.concurrent.ThreadLocalRandom;

@UtilityClass
public final class RandomDataGenerator {
    private static final String ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";
    private static final String NUMERIC = "0123456789";

    /** Identifies data created by this suite run, so leftovers can be found after a failed cleanup. */
    public static final String RUN_ID = "at" + randomString(ALPHA.toLowerCase() + NUMERIC, 6);

    public static int randomIntInRange(int bottom, int top) {
        return ThreadLocalRandom.current().nextInt(bottom, top + 1);
    }

    public static long randomLongInRange(long bottom, long top) {
        return ThreadLocalRandom.current().nextLong(bottom, top + 1);
    }

    public static boolean randomBoolean() {
        return ThreadLocalRandom.current().nextBoolean();
    }

    public static String randomAlphaString(int length) {
        return randomString(ALPHA, length);
    }

    public static String randomNumericString(int length) {
        return randomString(NUMERIC, length);
    }

    /**
     * A random name starting with {@link #RUN_ID}, {@code totalLength} characters long.
     * Use for free-text fields (names, titles) of data the suite creates.
     */
    public static String randomRunName(int totalLength) {
        String prefix = RUN_ID + "_";
        if (totalLength <= prefix.length()) {
            return randomAlphaString(totalLength);
        }
        return prefix + randomAlphaString(totalLength - prefix.length());
    }

    /** A temporary file of random text, deleted when the JVM exits; for upload scenarios. */
    public static File randomTempFile(String suffix, int sizeBytes) {
        try {
            Path file = Files.createTempFile(RUN_ID + "_", suffix);
            Files.writeString(file, randomAlphaString(sizeBytes));
            file.toFile().deleteOnExit();
            return file.toFile();
        } catch (IOException e) {
            throw new UncheckedIOException("Cannot create temp file", e);
        }
    }

    public static String randomFutureDate(int minDays, int maxDays) {
        return OffsetDateTime.now()
                .plusDays(randomIntInRange(minDays, maxDays))
                .format(DateTimeFormatter.ISO_OFFSET_DATE_TIME);
    }

    private static String randomString(String characters, int length) {
        StringBuilder result = new StringBuilder(length);
        for (int i = 0; i < length; i++) {
            result.append(
                    characters.charAt(
                            ThreadLocalRandom.current().nextInt(characters.length())
                    )
            );
        }

        return result.toString();
    }

    public static <T extends Enum<?>> T getRandomEnum(Class<T> enumClass) {
        T[] values = enumClass.getEnumConstants();

        return values[ThreadLocalRandom.current().nextInt(values.length)];
    }
}
