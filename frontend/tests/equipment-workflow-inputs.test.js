// frontend/tests/equipment-workflow-inputs.test.js

/** Проверяет дедупликацию EQ-входов тем же кодом, что исполняет n8n. */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

const workflow = JSON.parse(readFileSync(
  new URL("../../n8n/workflows/analysis-v2-pdf.json", import.meta.url),
  "utf8",
));
const node = workflow.nodes.find((item) => item.name === "Build Equipment Search Inputs");

test("workflow передаёт серверный план без повторной группировки и понижения уверенности", () => {
  const identities = [{ manufacturer: "Test", model: "EX-100", variant: "A", article: "001",
    status: "resolved", confidence: 0.97, properties: ["output_voltage"] }];
  const code = new Function("$", node.parameters.jsCode);
  const result = code(() => ({ first: () => ({ json: { equipment_search_identities: identities,
    items: [{ result: { facts: { equipment_identities: [{ ...identities[0], confidence: 0.58 }] } } }] } }) }));
  assert.deepEqual(result[0].json.identities, identities);
  assert.throws(() => code(() => ({ first: () => ({ json: {} }) })), /план EQ/);
});

test("выключенный EQ обходит поиск и сохраняет обычный маршрут", () => {
  const targets = (name, branch = 0) =>
    workflow.connections[name].main[branch].map((edge) => edge.node);
  assert.deepEqual(targets("Use Equipment Search", 1), ["Use Document Context"]);
  assert.deepEqual(targets("Use Equipment Results", 1), ["Restore Equipment Pages"]);
  assert.deepEqual(targets("Gate Collect Finalization Stage"), ["Finalize Findings"]);
});


for (const value of ["true", true, "false", false, undefined]) {
  test(`workflow передаёт unsafe=${String(value)} в Equipment Search`, () => {
    const start = workflow.nodes.find((entry) => entry.name === "Start Equipment Search");
    const expression = start.parameters.body.slice(3, -3).trim();
    const execute = new Function("$", "$json", "return " + expression);
    const body = JSON.parse(execute(() => ({ first: () => ({ json: {
      body: { allow_unverified_equipment_sources: value },
    } }) }), { identities: [{ manufacturer: "CHINT", model: "NXB-63" }] }));
    assert.equal(body.allow_unverified, value === "true" || value === true);
    assert.equal(body.identities[0].model, "NXB-63");
  });
}


for (const mode of ["pdf", "cad", "pdf-cad"]) {
  test(`${mode} отделяет нормативный план от опыта, учитывает редакцию и раздаёт все ссылки`, () => {
    const { nodes } = JSON.parse(readFileSync(new URL(`../../n8n/workflows/analysis-v2-${mode}.json`, import.meta.url), "utf8"));
    const js = name => nodes.find(item => item.name === name).parameters.jsCode;
    const fact = { category: "normative_control", comment: "Нужен норматив по напору", experience_query: "Только опыт",
      origin_assertions: [{ origin: "engineering_assertion", object_key: "B2", property_key: "head", conditions: ["пожар"] }] };
    const findings = [fact, fact, { ...fact, edition: "2025" }, { ...fact, category: "document_consistency" },
      { ...fact, status: "confirmed", normative_basis_sources: [{ source_id: "N1" }] }].map((row, i) => ({ ...row, finding_id: String(i) }));
    const [item, duplicate] = new Function("$input", js("Prepare Finding Normative Queries"))({ all: () => [
      { json: { findings, page_index: 0 } },
      { json: { findings: [{ ...fact, finding_id: "another" }], page_index: 1 } },
    ] });
    assert.equal(duplicate.json.normative_queries.length, 0);
    assert.equal(item.json.normative_queries.length, 2);
    assert.ok(item.json.normative_queries.every(q => q.includes("пожар") && !q.includes("Только опыт")));
    const enrich = new Function("$", "$json", "$itemIndex", js("Prepare Experience Queries"));
    const results = item.json.normative_queries.map(query => ({ query, sources: [{ text: query }] }));
    const read = name => ({ item, all: () => name === "Search Finding Norms"
      ? [{ json: { results } }, { json: { results: [] } }] : [item, duplicate] });
    const pooled = enrich(read, { results: [] }, 1).json.normative_candidates_by_finding;
    assert.equal(pooled.another[0].text, results[0].query);
    assert.throws(() => enrich(() => ({ all: () => [item, duplicate] }), { results: [] }, 1), /исходной страницей/);
    const output = enrich(read, { results }, 0).json.normative_candidates_by_finding;
    assert.deepEqual(output["0"], output["1"]);
    assert.notDeepEqual(output["1"], output["2"]);
    assert.deepEqual(output["3"], []);
    assert.deepEqual(output["4"], []);
    assert.throws(() => enrich(read, { results: [] }, 0), /неполный/);
  });
}


test("цитаты сохраняют отрицание, знак, единицу и редакцию", async () => {
  const { evidenceGroups } = await import("../src/js/features/analysis/finding-provenance.js");
  const rows = ["+10 м", "+10 м", "−10 м", "не +10 м", "+10 мм", "+10 м"].map((text, i) => ({
    page: i + 2, text, revision: i === 5 ? "2" : "1",
  }));
  const groups = evidenceGroups([...rows, rows[1]]);
  assert.equal(groups.length, 5);
  assert.deepEqual(groups[0].pages, [2, 3]);
});
