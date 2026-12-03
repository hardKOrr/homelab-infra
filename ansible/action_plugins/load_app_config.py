"""Controller implementation of tasks/apps/load-config.yml."""

from pathlib import Path

from ansible.errors import AnsibleError, AnsibleFileNotFound, AnsibleParserError
from ansible.plugins.action import ActionBase
from ansible.utils.vars import merge_hash


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _requires_connection = False

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        try:
            return {**result, **self.load_config(task_vars), "_ansible_no_log": True}
        except AnsibleError as error:
            return {**result, "failed": True, "msg": str(error)}

    def read_mapping(self, path, required):
        if path is None:
            return None
        try:
            data = self._loader.load_from_file(str(path), cache="none")
        except AnsibleFileNotFound:
            if not required:
                return None
            raise AnsibleError(f"Required config file {path} is missing.") from None
        except AnsibleParserError as error:
            # The regular Ansible parse error can quote lines of the instance file.
            # Report the parser's reason and position without the source excerpt.
            cause = error.orig_exc
            mark = getattr(cause, "problem_mark", None)
            if mark is not None:
                reason = cause.problem
                # Some parser messages include offending values (e.g. an alias name).
                if "'" in reason or '"' in reason:
                    reason = reason.split("'", 1)[0].split('"', 1)[0].rstrip()
                raise AnsibleError(
                    f"YAML parse error in {path}, line {mark.line + 1}, "
                    f"column {mark.column + 1}: {reason}."
                ) from None
            raise AnsibleError(f"Cannot read YAML config {path}: {type(cause or error).__name__}.") from None
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise AnsibleError(f"Invalid YAML config in {path}: expected a mapping.")
        return data

    def load_config(self, task_vars):
        args = self._task.args
        app = args["app"]
        instance = args["instance"]
        defaults_dir = Path(args["defaults_dir"])
        instance_dir = Path(args["config_dir"]) / "apps"

        base_file = self.read_mapping(defaults_dir / "_base.yml", required=True)
        app_file = self.read_mapping(defaults_dir / f"{app}.yml" if app else None,
                                     required=args["defaults_required"])
        instance_file = self.read_mapping(instance_dir / f"{instance}.yml" if instance else None,
                                          required=args["instance_required"])
        app_defaults = {}
        if app_file is not None:
            key = app.replace("-", "_") + "_defaults"
            if not isinstance(app_file.get(key), dict):
                raise AnsibleError(f"Invalid config in {defaults_dir / (app + '.yml')}: expected a {key} mapping.")
            app_defaults = app_file[key]

        # Extra vars can pin the job's source instance. An alternate load still
        # renders paths and names in the context of the instance being loaded.
        context = {**task_vars, "instance": instance or app, "app": app}
        with self._templar.set_temporary_context(available_variables=context):
            try:
                defaults = self._templar.template(merge_hash(
                    base_file["_base_defaults"], app_defaults, recursive=True))
                infra = self._templar.template(
                    "{{ (homelabinfra_config | default({})).infrastructure | default({}) }}")
                platform = {}
                for layer in defaults.get("platform_layers", []):
                    name, source = (layer["name"], layer["from"]) if isinstance(layer, dict) else (layer, layer)
                    platform[name] = infra.get(source, {})
                authored = self._templar.template(instance_file or {})
                config = defaults
                for layer in (platform, args["layer"], authored):
                    config = merge_hash(config, layer, recursive=True)
                methods = args.get("vault_methods", config.get("vault", {}).get("methods", "every"))
                if instance and (methods == "every" or config.get("hosting", {}).get("method", "") in methods):
                    item = self._templar.template(
                        "{{ ((homelabinfra_vault | default({})).apps | default({})).get(instance, {}) }}")
                    config = merge_hash(config, {"app": item}, recursive=True)
                # These values can contain secrets. Report template errors without
                # dumping the layer holding the unrenderable value.
                return {
                    "config": self._templar.template(config),
                    "defaults": self._templar.template(app_file or {}),
                    "authored": authored,
                    "instance_exists": instance_file is not None,
                }
            except (AnsibleError, KeyError, TypeError) as error:
                paths = f"{defaults_dir / (app + '.yml')}, " if app else ""
                paths += str(instance_dir / f"{instance}.yml") if instance else str(defaults_dir / "_base.yml")
                raise AnsibleError(f"Cannot merge app config for {paths}: {type(error).__name__}.") from None
