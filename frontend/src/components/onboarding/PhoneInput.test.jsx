import { describe, expect, it } from "vitest";

import { detectNorthAmericanCountry } from "./PhoneInput";

describe("detectNorthAmericanCountry", () => {
  it("detects a US area code", () => {
    expect(detectNorthAmericanCountry("4155552671")).toBe("US");
  });

  it("detects a Canadian area code", () => {
    expect(detectNorthAmericanCountry("4165552671")).toBe("CA");
  });

  it("does not guess before a complete NANP number is entered", () => {
    expect(detectNorthAmericanCountry("416555267")).toBeNull();
  });

  it("returns null for an unassigned or unsupported area code", () => {
    expect(detectNorthAmericanCountry("2005552671")).toBeNull();
  });

});
