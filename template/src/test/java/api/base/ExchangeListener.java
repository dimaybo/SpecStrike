package api.base;

import api.utils.ExchangeRecorder;
import org.testng.IInvokedMethod;
import org.testng.IInvokedMethodListener;
import org.testng.ITestResult;

/** Tells {@link ExchangeRecorder} which test or setup method the requests on this thread belong to. */
public class ExchangeListener implements IInvokedMethodListener {

    @Override
    public void beforeInvocation(IInvokedMethod method, ITestResult result) {
        String name = result.getTestClass().getName() + "#" + method.getTestMethod().getMethodName();
        if (method.isTestMethod()) {
            // Invocations so far = this one's data-provider position (methods of a class run one at a time).
            ExchangeRecorder.startTest(name, method.getTestMethod().getCurrentInvocationCount(), "test");
        } else {
            ExchangeRecorder.startTest(name, 0, "setup");
        }
    }

    @Override
    public void afterInvocation(IInvokedMethod method, ITestResult result) {
        ExchangeRecorder.endTest();
    }
}
