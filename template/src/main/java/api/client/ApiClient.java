package api.client;

import api.auth.AuthContext;
import api.auth.AuthProviders;
import api.utils.enums.http.RequestMethod;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import io.restassured.specification.RequestSpecification;
import lombok.experimental.UtilityClass;

import java.io.File;
import java.util.Map;

import static api.specification.RequestSpecificationFactory.getDefaultRequestSpecification;
import static api.utils.ApiLogCapture.getRequestAndResponse;
import static api.utils.ApiLogCapture.startCapture;
import static io.restassured.RestAssured.given;

@UtilityClass
public class ApiClient {

    /** JSON body ({@code payload} is serialized by Jackson). */
    public Response sendRequest(RequestMethod method, String path, Map<String, ?> queryParams, Object payload) {
        RequestSpecification request = prepare(queryParams);
        if (payload != null) {
            request.body(payload);
        }
        return execute(method, path, request);
    }

    /** {@code application/x-www-form-urlencoded} body. */
    public Response sendFormRequest(RequestMethod method, String path, Map<String, ?> queryParams, Map<String, ?> formParams) {
        RequestSpecification request = prepare(queryParams).contentType(ContentType.URLENC);
        if (formParams != null) {
            request.formParams(formParams);
        }
        return execute(method, path, request);
    }

    /** {@code multipart/form-data} body: a {@link File} value becomes a file part, anything else a text part. */
    public Response sendMultipartRequest(RequestMethod method, String path, Map<String, ?> queryParams, Map<String, ?> parts) {
        RequestSpecification request = prepare(queryParams).contentType(ContentType.MULTIPART);
        if (parts != null) {
            parts.forEach((name, value) -> {
                if (value instanceof File file) {
                    request.multiPart(name, file);
                } else {
                    request.multiPart(name, String.valueOf(value));
                }
            });
        }
        return execute(method, path, request);
    }

    public <T> Response sendRequestValidateSchema(RequestMethod method, String path, Map<String, ?> queryParams, Object payload, int expectedStatusCode, Class<T> expectedResponseModel) {
        Response response = sendRequestValidateStatus(method, path, queryParams, payload, expectedStatusCode);
        validateResponseModel(response, expectedResponseModel);

        return response;
    }

    public Response sendRequestValidateStatus(RequestMethod method, String path, Map<String, ?> queryParams, Object payload, int expectedStatusCode) {
        Response response = sendRequest(method, path, queryParams, payload);
        validateStatusCode(response, expectedStatusCode);

        return response;
    }

    /** Asserts the status, and the body model when {@code expectedResponseModel} is not null. */
    public <T> Response validate(Response response, int expectedStatusCode, Class<T> expectedResponseModel) {
        validateStatusCode(response, expectedStatusCode);
        if (expectedResponseModel != null) {
            validateResponseModel(response, expectedResponseModel);
        }
        return response;
    }

    private RequestSpecification prepare(Map<String, ?> queryParams) {
        startCapture();

        RequestSpecification request = given()
                .spec(getDefaultRequestSpecification());

        String role = AuthContext.currentRole();
        if (role != null) {
            AuthProviders.get().authenticate(request, role);
        }

        if (queryParams != null) {
            request.queryParams(queryParams);
        }
        return request;
    }

    private Response execute(RequestMethod method, String path, RequestSpecification request) {
        return switch (method) {
            case GET -> request.get(path);
            case POST -> request.post(path);
            case PUT -> request.put(path);
            case DELETE -> request.delete(path);
            case PATCH -> request.patch(path);
            case HEAD -> request.head(path);
        };
    }

    private void validateStatusCode(Response response, int expectedStatusCode) {
        if (response.getStatusCode() != expectedStatusCode) {
            throw new AssertionError(
                    String.format(
                            "Unexpected response status code. Expected: %d, actual: %d%n%n%s",
                            expectedStatusCode,
                            response.getStatusCode(),
                            getRequestAndResponse()
                    )
            );
        }
    }

    private <T> void validateResponseModel(Response response, Class<T> expectedResponseModel) {
        try {
            response.as(expectedResponseModel);
        } catch (Exception e) {
            throw new AssertionError(
                    String.format(
                            "Response does not match expected model: %s%n%n%s",
                            expectedResponseModel.getSimpleName(),
                            getRequestAndResponse()
                    ),
                    e
            );
        }
    }
}
