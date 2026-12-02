import test from "node:test";
import assert from "node:assert/strict";
import {
  compatibleExits, freeInbounds, routeFormValues,
} from "../../app/dashboard/src/service/managedRouteValues.ts";
import { groupHosts } from "../../app/dashboard/src/components/hostsDialog/hostPayload.ts";

const catalog = {
  inbounds: ["first", "second", "legacy", "available"].map((tag, index) => ({
    tag, port: 443 + index, legacy_cascade: tag === "legacy",
  })),
  routes: [{entry_inbound_tag: "first"}, {entry_inbound_tag: "second"}],
  exits: [
    {id: 1, inbounds: [{tag: "vpn", cascade: false}, {tag: "cascade", cascade: true}]},
    {id: 2, inbounds: [{tag: "vpn", cascade: false}]},
  ],
};

test("a new route only offers currently unclaimed listener ports", () => {
  assert.deepEqual(freeInbounds(catalog).map(source => source.tag), ["available"]);
});

test("Xray offers only cascade-capable inbounds and excludes exits without one", () => {
  const xray = compatibleExits(catalog.exits, "xray");
  assert.deepEqual(xray.map(node => [node.id, node.inbounds.map(inbound => inbound.tag)]), [[1, ["cascade"]]]);
  assert.deepEqual(compatibleExits(catalog.exits, "haproxy"), catalog.exits);
});

test("binding regroups the existing host with its identity and effective public address", () => {
  const values = routeFormValues({
    id: 9, profile_inbound_tag: "de-vpn", public_address: "ru.example", public_port: 8443, entry_node_id: 21,
  });
  const host = {host_id: 17, remark: "VPN", manual_route_fields: {port: 777}, ...values};
  const payload = groupHosts([host], ["ru-old", "de-vpn"]);
  assert.deepEqual(payload["ru-old"], []);
  const [record] = payload["de-vpn"];
  assert.equal(record.id, 17);
  assert.equal(record.managed_route_id, 9);
  assert.equal(record.address, "ru.example");
  assert.equal(record.port, 8443);
  assert.equal(record.security, "inbound_default");
  assert.deepEqual(record.node_ids, [21]);
  assert.equal(record.manual_route_fields, undefined);
});
