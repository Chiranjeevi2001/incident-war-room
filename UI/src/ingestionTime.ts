const timeZone = "Asia/Kolkata";
const dateParts = { day: "2-digit", month: "short", year: "numeric", timeZone } as const;
const clock = new Intl.DateTimeFormat("en-GB", {
  ...dateParts, hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const day = new Intl.DateTimeFormat("en-GB", dateParts);

export const istTimestamp = (value: string) => clock.format(new Date(value)) + " IST";
export const istLogDate = (isoDay: string) => day.format(new Date(isoDay + "T00:00:00+05:30"));
export const istExecutionDay = (value: string) => day.format(new Date(value));
