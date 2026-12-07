import {
  DndContext,
  DragEndEvent,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { restrictToVerticalAxis } from "@dnd-kit/modifiers";
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import AddIcon from "@mui/icons-material/Add";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import DragIndicatorIcon from "@mui/icons-material/DragIndicator";
import {
  Autocomplete,
  Box,
  Button,
  IconButton,
  MenuItem,
  Select,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TextField,
  Typography,
} from "@mui/material";
import { FC, Fragment } from "react";
import {
  Control,
  Controller,
  FieldErrors,
  UseFormSetValue,
  useFieldArray,
  useFormState,
  useWatch,
} from "react-hook-form";

import { Schema } from "./modelRuleForm/ModelRuleFormSchema";
import { EDITABLE_DEFAULT_VALUE_TYPES } from "./modelRuleForm/modelRuleFormConversion";

import {
  HeaderTableCell,
  HeaderTableRow,
  StyledTableRow,
} from "components/common/Table";
import { getReorderIndices } from "components/entity/entityForm/AttributesFields";
import { useTranslation } from "hooks/useTranslation";
import { AttributeTypes, BaseAttributeTypes } from "services/Constants";
import { fuzzyMatch } from "services/StringUtil";

interface Referral {
  id: number;
  name: string;
}

interface Props {
  control: Control<Schema>;
  setValue: UseFormSetValue<Schema>;
  referralEntities: Referral[];
}

const ATTRIBUTE_TYPE_OPTIONS = Object.values(AttributeTypes);

const isObjectType = (type: number): boolean =>
  (type & BaseAttributeTypes.object) !== 0;

interface RowProps {
  control: Control<Schema>;
  setValue: UseFormSetValue<Schema>;
  referralEntities: Referral[];
  index: number;
  // Stable id of the row used by the drag-and-drop context
  sortableId: string;
  onRemove: () => void;
}

const AttributeRow: FC<RowProps> = ({
  control,
  setValue,
  referralEntities,
  index,
  sortableId,
  onRemove,
}) => {
  const { t } = useTranslation();
  const { errors } = useFormState({ control });
  const type = useWatch({ control, name: `attributes.${index}.type` });
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: sortableId });
  const rowStyle = {
    transform: CSS.Transform.toString(transform),
    transition,
    ...(isDragging
      ? { position: "relative" as const, zIndex: 1, opacity: 0.7 }
      : {}),
  };
  const referralError = (errors as FieldErrors<Schema>).attributes?.[index]
    ?.referral?.message;

  return (
    <StyledTableRow ref={setNodeRef} style={rowStyle}>
      <TableCell sx={{ verticalAlign: "top", width: "60px" }}>
        <IconButton
          ref={setActivatorNodeRef}
          aria-label={t("modelRule.form.reorderAttribute")}
          {...attributes}
          {...listeners}
          sx={{ cursor: isDragging ? "grabbing" : "grab" }}
        >
          <DragIndicatorIcon />
        </IconButton>
      </TableCell>
      <TableCell sx={{ verticalAlign: "top" }}>
        <Controller
          name={`attributes.${index}.name`}
          control={control}
          render={({ field, fieldState }) => (
            <TextField
              {...field}
              size="small"
              fullWidth
              placeholder={t("modelRule.form.attrName")}
              error={fieldState.invalid}
              helperText={fieldState.error?.message}
            />
          )}
        />
      </TableCell>
      <TableCell sx={{ verticalAlign: "top" }}>
        <Controller
          name={`attributes.${index}.type`}
          control={control}
          render={({ field }) => (
            <Select
              {...field}
              size="small"
              fullWidth
              onChange={(event) => {
                const nextType = Number(event.target.value);
                field.onChange(nextType);
                // Referral and default value only apply to some types
                if (!isObjectType(nextType)) {
                  setValue(`attributes.${index}.referral`, [], {
                    shouldDirty: true,
                  });
                }
                setValue(`attributes.${index}.defaultValue`, "", {
                  shouldDirty: true,
                });
              }}
            >
              {ATTRIBUTE_TYPE_OPTIONS.map((option) => (
                <MenuItem key={option.type} value={option.type}>
                  {option.name}
                </MenuItem>
              ))}
            </Select>
          )}
        />
      </TableCell>
      <TableCell sx={{ verticalAlign: "top" }}>
        {isObjectType(type) && (
          <Controller
            name={`attributes.${index}.referral`}
            control={control}
            render={({ field }) => (
              <Autocomplete
                {...field}
                multiple
                size="small"
                options={referralEntities}
                getOptionLabel={(option: Referral) => option.name}
                filterOptions={(options, state) =>
                  options.filter((option) =>
                    fuzzyMatch(option.name, state.inputValue),
                  )
                }
                isOptionEqualToValue={(option: Referral, value: Referral) =>
                  option.id === value.id
                }
                onChange={(_e, value: Referral[]) =>
                  setValue(`attributes.${index}.referral`, value, {
                    shouldDirty: true,
                    shouldValidate: true,
                  })
                }
                renderInput={(params) => (
                  <TextField
                    {...params}
                    placeholder={t("modelRule.form.selectPlaceholder")}
                    error={referralError !== undefined}
                    helperText={referralError}
                  />
                )}
              />
            )}
          />
        )}
      </TableCell>
      <TableCell sx={{ verticalAlign: "top" }}>
        {EDITABLE_DEFAULT_VALUE_TYPES.has(type) ? (
          <Controller
            name={`attributes.${index}.defaultValue`}
            control={control}
            render={({ field }) =>
              type === AttributeTypes.boolean.type ? (
                <Select {...field} size="small" fullWidth displayEmpty>
                  <MenuItem value="">
                    {t("modelRule.form.booleanEmpty")}
                  </MenuItem>
                  <MenuItem value="true">true</MenuItem>
                  <MenuItem value="false">false</MenuItem>
                </Select>
              ) : (
                <TextField
                  {...field}
                  size="small"
                  fullWidth
                  type={type === AttributeTypes.number.type ? "number" : "text"}
                  placeholder={t("modelRule.form.defaultValue")}
                />
              )
            }
          />
        ) : (
          <Typography variant="caption" color="textSecondary">
            {t("modelRule.form.defaultValueUnsupported")}
          </Typography>
        )}
      </TableCell>
      <TableCell sx={{ verticalAlign: "top" }}>
        <IconButton
          aria-label={t("modelRule.form.removeAttribute")}
          onClick={onRemove}
        >
          <DeleteOutlineIcon />
        </IconButton>
      </TableCell>
    </StyledTableRow>
  );
};

export const ModelRuleForm: FC<Props> = ({
  control,
  setValue,
  referralEntities,
}) => {
  const { t } = useTranslation();
  const { fields, append, remove, move } = useFieldArray({
    control,
    name: "attributes",
  });

  const sensors = useSensors(
    // Require a small drag distance so clicks on inputs are not swallowed
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    // Keep keyboard-based reordering available for accessibility
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  );

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (over == null) {
      return;
    }
    const indices = getReorderIndices(
      fields.map((field) => field.id),
      String(active.id),
      String(over.id),
    );
    if (indices == null) {
      return;
    }
    move(indices.oldIndex, indices.newIndex);
  };

  return (
    <Box display="flex" flexDirection="column" gap="24px">
      <Controller
        name="name"
        control={control}
        render={({ field, fieldState }) => (
          <TextField
            {...field}
            label={t("modelRule.form.name")}
            required
            error={fieldState.invalid}
            helperText={fieldState.error?.message}
          />
        )}
      />
      <Controller
        name="note"
        control={control}
        render={({ field }) => (
          <TextField {...field} label={t("modelRule.form.note")} />
        )}
      />

      <Box>
        <Typography variant="h3" sx={{ mb: "8px" }}>
          {t("modelRule.form.attributes")}
        </Typography>
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          modifiers={[restrictToVerticalAxis]}
          onDragEnd={handleDragEnd}
        >
          <Table>
            <TableHead>
              <HeaderTableRow>
                <HeaderTableCell width="60px">
                  {t("modelRule.form.reorderHeader")}
                </HeaderTableCell>
                <HeaderTableCell>
                  {t("modelRule.form.attrName")}
                </HeaderTableCell>
                <HeaderTableCell>
                  {t("modelRule.form.attrType")}
                </HeaderTableCell>
                <HeaderTableCell>
                  {t("modelRule.form.referral")}
                </HeaderTableCell>
                <HeaderTableCell>
                  {t("modelRule.form.defaultValue")}
                </HeaderTableCell>
                <HeaderTableCell />
              </HeaderTableRow>
            </TableHead>
            <TableBody>
              <SortableContext
                items={fields.map((field) => field.id)}
                strategy={verticalListSortingStrategy}
              >
                {fields.map((field, index) => (
                  <Fragment key={field.id}>
                    <AttributeRow
                      control={control}
                      setValue={setValue}
                      referralEntities={referralEntities}
                      index={index}
                      sortableId={field.id}
                      onRemove={() => remove(index)}
                    />
                  </Fragment>
                ))}
              </SortableContext>
            </TableBody>
          </Table>
        </DndContext>
        <Button
          startIcon={<AddIcon />}
          onClick={() =>
            append({
              name: "",
              type: AttributeTypes.string.type,
              referral: [],
              defaultValue: "",
            })
          }
          sx={{ mt: "8px" }}
        >
          {t("modelRule.form.addAttribute")}
        </Button>
      </Box>
    </Box>
  );
};
