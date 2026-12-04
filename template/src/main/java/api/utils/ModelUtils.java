package api.utils;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import lombok.experimental.UtilityClass;

import java.util.LinkedHashMap;
import java.util.Map;

@UtilityClass
public class ModelUtils {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    /**
     * A mutable map of the model's JSON fields, for building malformed payloads:
     * start from a valid random model, then remove or replace the one field a scenario targets.
     */
    public static Map<String, Object> toMap(Object model) {
        return new LinkedHashMap<>(MAPPER.convertValue(model, new TypeReference<Map<String, Object>>() {
        }));
    }
}
