import { describe, expect, it } from "vitest";

import {
  parseTagsInput,
  resolveRangeDates,
} from "@/lib/domain/annotation-range";

describe("annotation-range", () => {
  describe("GIVEN a comma-separated tag field", () => {
    describe("WHEN parseTagsInput is called", () => {
      it("THEN it trims, drops empties and de-duplicates case-insensitively", () => {
        expect.assertions(1);

        expect(parseTagsInput(" shower, Shower ,, hot water ")).toEqual([
          "shower",
          "hot water",
        ]);
      });
    });

    describe("WHEN the field is blank", () => {
      it("THEN no tags are returned", () => {
        expect.assertions(1);

        expect(parseTagsInput("  ")).toEqual([]);
      });
    });
  });

  describe("GIVEN start and end datetime-local values", () => {
    describe("WHEN both are valid and in order", () => {
      it("THEN both are returned as ISO strings", () => {
        expect.assertions(1);

        const start = new Date("2026-12-09T17:21");
        const end = new Date("2026-12-09T17:33");

        expect(
          resolveRangeDates("2026-12-09T17:21", "2026-12-09T17:33")
        ).toEqual({ date: start.toISOString(), end_date: end.toISOString() });
      });
    });

    describe("WHEN the end equals the start", () => {
      it("THEN it is a point and no end is sent", () => {
        expect.assertions(1);

        const start = new Date("2026-12-09T17:21");

        expect(
          resolveRangeDates("2026-12-09T17:21", "2026-12-09T17:21")
        ).toEqual({ date: start.toISOString() });
      });
    });

    describe("WHEN the end comes before the start", () => {
      it("THEN the two are swapped", () => {
        expect.assertions(1);

        const early = new Date("2026-12-09T17:21");
        const late = new Date("2026-12-09T17:33");

        expect(
          resolveRangeDates("2026-12-09T17:33", "2026-12-09T17:21")
        ).toEqual({ date: early.toISOString(), end_date: late.toISOString() });
      });
    });

    describe("WHEN the end is blank", () => {
      it("THEN only the start is returned", () => {
        expect.assertions(1);

        expect(resolveRangeDates("2026-12-09T17:21", "")).toEqual({
          date: new Date("2026-12-09T17:21").toISOString(),
        });
      });
    });
  });
});
