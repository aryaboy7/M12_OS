/* Native arm64 app entry point: embed the app's own CPython runtime. */
#include <Python.h>
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int set_string(PyConfig *cfg, wchar_t **field, const char *value) {
    PyStatus s = PyConfig_SetBytesString(cfg, field, value);
    if (PyStatus_Exception(s)) {
        PyConfig_Clear(cfg);
        Py_ExitStatusException(s);
    }
    return 0;
}

int main(int argc, char **argv) {
    char raw[PATH_MAX], exe[PATH_MAX], contents[PATH_MAX];
    char python_home[PATH_MAX], bootstrap[PATH_MAX];
    uint32_t size = sizeof(raw);
    if (_NSGetExecutablePath(raw, &size) != 0 || !realpath(raw, exe)) {
        fprintf(stderr, "M12 OS: unable to locate app bundle\n");
        return 1;
    }
    if (snprintf(contents, sizeof(contents), "%s", exe) >= (int)sizeof(contents)) return 1;
    char *p = strrchr(contents, '/');
    if (!p) return 1;
    *p = '\0';
    p = strrchr(contents, '/');
    if (!p) return 1;
    *p = '\0';
    if (snprintf(python_home, sizeof(python_home), "%s/Resources/Python", contents)
        >= (int)sizeof(python_home)) return 1;
    if (snprintf(bootstrap, sizeof(bootstrap), "%s/Resources/bootstrap.py", contents)
        >= (int)sizeof(bootstrap)) return 1;

    PyConfig cfg;
    PyConfig_InitIsolatedConfig(&cfg);
    cfg.parse_argv = 0;
    cfg.write_bytecode = 0;
    cfg.user_site_directory = 0;
    cfg.use_environment = 0;
    set_string(&cfg, &cfg.program_name, exe);
    set_string(&cfg, &cfg.executable, exe);
    set_string(&cfg, &cfg.home, python_home);
    set_string(&cfg, &cfg.run_filename, bootstrap);
    PyStatus s = PyConfig_SetBytesArgv(&cfg, argc, argv);
    if (PyStatus_Exception(s)) {
        PyConfig_Clear(&cfg);
        Py_ExitStatusException(s);
    }
    s = Py_InitializeFromConfig(&cfg);
    PyConfig_Clear(&cfg);
    if (PyStatus_Exception(s)) Py_ExitStatusException(s);
    return Py_RunMain();
}
