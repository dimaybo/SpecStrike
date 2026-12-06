package api.core;

import api.config.Config;
import org.testng.annotations.Test;

import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/** Core test of the template, run from template/ with -Dsuite=src/test/resources/testng/core-suite.xml. */
public class ConfigTest {

    @Test
    public void placeholdersAreReadFromTheEnvironment() {
        Map<String, String> environment = Map.of("QA_ADMIN_PASSWORD", "s3cr$t\\x", "QA_PREFIX", "qa");

        assertThat(Config.expand("role.admin.password", "${QA_ADMIN_PASSWORD}", environment)).isEqualTo("s3cr$t\\x");
        assertThat(Config.expand("role.admin.username", "${QA_PREFIX}-admin", environment)).isEqualTo("qa-admin");
        assertThat(Config.expand("role.admin.username", "plain $ value", environment)).isEqualTo("plain $ value");
    }

    @Test
    public void aMissingVariableNamesTheCredentialAndTheVariable() {
        assertThatThrownBy(() -> Config.expand("role.admin.password", "${QA_MISSING}", Map.of()))
                .isInstanceOf(IllegalStateException.class)
                .hasMessage("Credential 'role.admin.password' needs the environment variable QA_MISSING, which is not set");
    }
}
