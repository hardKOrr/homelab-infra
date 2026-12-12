# MQTT consumers

Frigate and Home Assistant accept `app.mqtt.instance`, the instance name of a deployed
Mosquitto broker. Deploy the broker first with Deploy App (`app=mosquitto`, its instance
name); its `apps` registry entry supplies the host and MQTT port. Use `app.mqtt.host` for a
manual Frigate broker instead. Config Doctor rejects using both selectors.

`deploy-consumer.yml` runs before consumer provisioning. It preserves the hidden
`mqtt_password` in `homelab-infra/apps/<consumer>`, generating one when empty, and records
`mqtt_username` as the consumer instance name. It adds the login through the owned broker
container's `mosquitto_passwd`, keeps an existing hash byte for byte, reloads the broker,
and declares TCP egress to only that endpoint through the shared firewall operation.
The cluster firewall uses its node alias for Kubernetes consumers.

Frigate seeds its config once, preserving later UI changes. Home Assistant creates MQTT
through its authenticated config flow only when there is no MQTT integration; an existing
integration stays as it is. Changing a selector does not migrate existing application
settings or revoke a previous broker's login: remove the consumer before switching
brokers, then update its application settings or deliberately reseed its config.

`remove-consumer.yml` deletes only the login named after the consumer, retaining its
Vaultwarden password for redeployment. If the broker registry entry or its owned guest
is absent, Remove reports that it skipped revocation and continues. A present but
mismatched broker or a failed password-file operation still stops removal. A directory lock in `scripts/password-file.py`
serializes membership checks and edits. This helper requires the registered broker's
owned guest and current config; it never creates or replaces a missing password file.
