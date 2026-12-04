package api.utils;

import api.client.ApiClient;
import api.models.AbstractModel;
import api.utils.enums.http.RequestMethod;
import io.restassured.response.Response;
import lombok.experimental.UtilityClass;

import java.util.Map;

@UtilityClass
public class RestUtils {

    /**
     * Base method sendRequest()
     */
    public static  <M extends AbstractModel> Response sendRequest(RequestMethod method, String specificResourceUri, Map<String, ?> queryParams, M payload) {
        return ApiClient.sendRequest(method, specificResourceUri, queryParams, payload);
    }

    public static Response sendRequest(RequestMethod method, String path) {
        return sendRequest(method, path, null, null);
    }

    /**
     * Base method sendRequestValidateStatus()
     */
    public static <M extends AbstractModel> Response sendRequestValidateStatus(RequestMethod method, String path, Map<String, ?> queryParams, M payload, int expectedStatusCode) {
        return ApiClient.sendRequestValidateStatus(method, path, queryParams, payload, expectedStatusCode);
    }

    public static <M extends AbstractModel> Response sendRequestValidateStatus(RequestMethod method, String path, M payload, int expectedStatusCode) {
        return sendRequestValidateStatus(method, path, null, payload, expectedStatusCode
        );
    }

    public static Response sendRequestValidateStatus(RequestMethod method, String path, Map<String, ?> queryParams, int expectedStatusCode) {
        return sendRequestValidateStatus(method, path, queryParams, null, expectedStatusCode);
    }

    public static Response sendRequestValidateStatus(RequestMethod method, String path, int expectedStatusCode) {
        return sendRequestValidateStatus(method, path, null, null, expectedStatusCode);
    }

    /**
     * Base method sendRequestValidateSchema
     */
    public static <M extends AbstractModel, T> Response sendRequestValidateSchema(RequestMethod method, String path, M payload, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.sendRequestValidateSchema(method, path, null, payload, expectedStatusCode, expectedResponseModel);
    }

    public static <T> Response sendRequestValidateSchema(RequestMethod method, String path, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.sendRequestValidateSchema(method, path, null, null, expectedStatusCode, expectedResponseModel);
    }

    public static <M extends AbstractModel, T> Response sendRequestValidateSchema(RequestMethod method, String path, Map<String, ?> queryParams, M payload, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.sendRequestValidateSchema(method, path, queryParams, payload, expectedStatusCode, expectedResponseModel);
    }

    public static <T> Response sendRequestValidateSchema(RequestMethod method, String path, Map<String, ?> queryParams, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.sendRequestValidateSchema(method, path, queryParams, null, expectedStatusCode, expectedResponseModel);
    }

    /**
     * Raw variants: payload is any object (e.g. a Map with deliberately invalid field types), not a model.
     */
    public static Response sendRawRequestValidateStatus(RequestMethod method, String path, Map<String, ?> queryParams, Object payload, int expectedStatusCode) {
        return ApiClient.sendRequestValidateStatus(method, path, queryParams, payload, expectedStatusCode);
    }

    public static Response sendRawRequestValidateStatus(RequestMethod method, String path, Object payload, int expectedStatusCode) {
        return ApiClient.sendRequestValidateStatus(method, path, null, payload, expectedStatusCode);
    }

    /**
     * Form variants: application/x-www-form-urlencoded body.
     */
    public static Response sendFormRequestValidateStatus(RequestMethod method, String path, Map<String, ?> formParams, int expectedStatusCode) {
        return ApiClient.validate(ApiClient.sendFormRequest(method, path, null, formParams), expectedStatusCode, null);
    }

    public static <T> Response sendFormRequestValidateSchema(RequestMethod method, String path, Map<String, ?> formParams, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.validate(ApiClient.sendFormRequest(method, path, null, formParams), expectedStatusCode, expectedResponseModel);
    }

    /**
     * Multipart variants: multipart/form-data body; a java.io.File value becomes a file part.
     */
    public static Response sendMultipartRequestValidateStatus(RequestMethod method, String path, Map<String, ?> parts, int expectedStatusCode) {
        return ApiClient.validate(ApiClient.sendMultipartRequest(method, path, null, parts), expectedStatusCode, null);
    }

    public static <T> Response sendMultipartRequestValidateSchema(RequestMethod method, String path, Map<String, ?> parts, int expectedStatusCode, Class<T> expectedResponseModel) {
        return ApiClient.validate(ApiClient.sendMultipartRequest(method, path, null, parts), expectedStatusCode, expectedResponseModel);
    }
}