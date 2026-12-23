import { z } from "zod";

import { translate } from "i18n/config";

const attributeSchema = z.object({
  name: z.string().min(1, translate("modelRule.form.attrNameRequired")),
  type: z.number(),
  // Text as entered in the form; converted to the API value on submit
  defaultValue: z.string().default(""),
  // The default value as received from the API. Kept so that rules whose
  // default value cannot be edited here (array types) are not cleared on save.
  defaultValueRaw: z.unknown().optional(),
});

export const schema = z.object({
  name: z.string().min(1, translate("modelRule.form.nameRequired")),
  note: z.string().default(""),
  attributes: z.array(attributeSchema).default([]),
});

export type Schema = z.infer<typeof schema>;
