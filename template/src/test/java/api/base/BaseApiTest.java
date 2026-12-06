package api.base;

import api.auth.AuthContext;
import api.cleanup.Cleanup;
import api.config.Config;
import io.restassured.RestAssured;
import org.testng.annotations.AfterClass;
import org.testng.annotations.AfterMethod;
import org.testng.annotations.Listeners;
import org.testng.annotations.BeforeSuite;
import org.testng.annotations.Optional;
import org.testng.annotations.Parameters;


@Listeners(ExchangeListener.class)  // records each test's HTTP exchanges for atg's test browser
public abstract class BaseApiTest {

    @Parameters("ENV")
    @BeforeSuite
    public void initTestData(@Optional("QA") String env) {
        if (System.getProperty("env") == null) {
            System.setProperty("env", env.toLowerCase());
        }

        RestAssured.baseURI = Config.getBaseUrl();
        RestAssured.enableLoggingOfRequestAndResponseIfValidationFails();
    }

    @AfterMethod(alwaysRun = true)
    public void resetAuthContext() {
        AuthContext.reset();
    }

    @AfterClass(alwaysRun = true)
    public void cleanupCreatedData() {
        AuthContext.reset();
        Cleanup.runAll();
    }

    protected void logStep(String message) {
        System.out.println("STEP: " + message);
    }
}
