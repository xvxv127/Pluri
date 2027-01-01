import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { describeCheck } from "./check-messages";

const PLAN_PY = join(
  dirname(fileURLToPath(import.meta.url)),
  "../../../api/src/pluri_api/orders/plan.py",
);

describe("describeCheck", () => {
  it("has a message for every check code in plan.py", () => {
    const source = readFileSync(PLAN_PY, "utf8");
    const codes = [...source.matchAll(/^([A-Z_]+) = "([A-Z_]+)"$/gm)].map(
      (match) => match[2],
    );
    expect(codes.length).toBeGreaterThan(0);
    for (const code of codes) {
      const message = describeCheck(code ?? "");
      expect(message.length).toBeGreaterThan(0);
      expect(message).not.toBe("This account cannot take the order.");
    }
  });

  it("gives a generic sentence for an unknown code", () => {
    expect(describeCheck("NOT_A_REAL_CODE")).toBe(
      "This account cannot take the order.",
    );
  });
});
