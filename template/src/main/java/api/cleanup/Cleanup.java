package api.cleanup;

import api.client.ApiClient;
import api.utils.enums.http.RequestMethod;
import lombok.experimental.UtilityClass;

import java.util.ArrayDeque;
import java.util.Deque;

/**
 * Records how to delete data a helper created; {@code BaseApiTest} runs the calls after each test class,
 * newest first. Cleanup is best effort: a failed call is logged and never fails a test.
 * TestNG runs every method of a class on one thread under {@code parallel="classes"}, so a per-thread queue is per-class.
 */
@UtilityClass
public class Cleanup {

    private static final ThreadLocal<Deque<Runnable>> actions = ThreadLocal.withInitial(ArrayDeque::new);

    public static void register(RequestMethod method, String path) {
        actions.get().push(() -> ApiClient.sendRequest(method, path, null, null));
    }

    public static void register(Runnable action) {
        actions.get().push(action);
    }

    public static void runAll() {
        Deque<Runnable> queue = actions.get();
        while (!queue.isEmpty()) {
            try {
                queue.pop().run();
            } catch (RuntimeException e) {
                System.out.println("CLEANUP FAILED (ignored): " + e.getMessage());
            }
        }
        actions.remove();
    }
}
