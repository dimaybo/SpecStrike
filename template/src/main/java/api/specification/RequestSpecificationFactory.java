package api.specification;

import io.restassured.builder.RequestSpecBuilder;
import io.restassured.filter.log.RequestLoggingFilter;
import io.restassured.filter.log.ResponseLoggingFilter;
import io.restassured.http.ContentType;
import io.restassured.specification.RequestSpecification;
import api.utils.ExchangeRecorder;
import lombok.experimental.UtilityClass;

import static api.utils.ApiLogCapture.getRequestCapture;
import static api.utils.ApiLogCapture.getResponseCapture;
import static api.utils.ApiLogCapture.isLogAllEnabled;


@UtilityClass
public final class RequestSpecificationFactory {

    public static RequestSpecification getDefaultRequestSpecification() {
        RequestSpecBuilder builder = new RequestSpecBuilder()
                .setContentType(ContentType.JSON)
                .setAccept(ContentType.JSON)
                .addFilter(new RequestLoggingFilter(getRequestCapture()))
                .addFilter(new ResponseLoggingFilter(getResponseCapture()))
                .addFilter(ExchangeRecorder.filter());

        if (isLogAllEnabled()) {
            builder
                    .addFilter(new RequestLoggingFilter())
                    .addFilter(new ResponseLoggingFilter());
        }

        return builder.build();
    }
}
