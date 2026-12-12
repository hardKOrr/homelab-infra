# Zigbee2MQTT

Docker on an owned VM runs one radio client. `deploy-prepare.yml` resolves the SLZB
serial endpoint or USB mapping and checks all configured Home Assistant and Zigbee2MQTT
instances for radio conflicts. Disable Home Assistant's coordinator by selecting `usb`
with an empty `usb_mapping` before giving its radio to Zigbee2MQTT; remove any existing
ZHA integration in Home Assistant as well.

Name a deployed Mosquitto in `app.mqtt.instance`; Home Assistant must use that broker
for discovery. Each Zigbee2MQTT instance publishes under its own instance name.
`app.adapter` must match the coordinator firmware (`zstack` or `ember`, for example).
The frontend uses the shared forward-auth route.

`main.yml` seeds configuration once. Managed connection settings override it through
[environment variables](https://www.zigbee2mqtt.io/guide/configuration/).
The app generates its network key and PAN identity in its data directory. Backup stops
the container and archives that whole directory; restore uses the shared swap operation.
Never replace the generated configuration during a repeat deployment.
