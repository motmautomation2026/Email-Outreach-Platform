import { describe, expect, it } from "vitest";

import { bounceTone, countChange, formatRate, rateChange, replyTone } from "@/lib/metrics";
import type { MetricTotals } from "@/types/analytics";

const totals = (values: Partial<MetricTotals>) => ({ contacted: 100, ...values }) as MetricTotals;

describe("metric colours", () => {
  it.each([
    [0, "good"],
    [1.99, "good"],
    [2, "warn"],
    [5, "warn"],
    [5.01, "bad"],
  ])("a bounce rate of %s%% is %s", (rate, tone) => expect(bounceTone(rate, 100)).toBe(tone));

  it.each([
    [0.99, "bad"],
    [1, "warn"],
    [3, "warn"],
    [3.01, "good"],
  ])("a reply rate of %s%% is %s", (rate, tone) => expect(replyTone(rate, 100)).toBe(tone));

  it("say nothing when nobody was contacted", () => {
    expect([bounceTone(0, 0), replyTone(0, 0)]).toEqual(["neutral", "neutral"]);
    expect(formatRate(0, { contacted: 0 })).toBe("–");
  });
});

describe("change since the previous period", () => {
  it("is in percent for counts", () => {
    expect(countChange(150, 100)).toEqual({ text: "50%", direction: "up" });
    expect(countChange(50, 100)).toEqual({ text: "50%", direction: "down" });
    expect(countChange(0, 0)).toEqual({ text: "0%", direction: "same" });
    expect(countChange(5, 0)).toBeNull();
  });

  it("is in points for rates", () => {
    const rate = (t: MetricTotals) => t.reply_rate;
    expect(rateChange(rate, totals({ reply_rate: 4 }), totals({ reply_rate: 5.5 }))).toEqual({
      text: "1.5 pts",
      direction: "down",
    });
    expect(rateChange(rate, totals({ reply_rate: 4 }), totals({ reply_rate: 4.04 }))?.direction).toBe("same");
    expect(rateChange(rate, totals({ reply_rate: 4 }), totals({ contacted: 0 }))).toBeNull();
  });
});
