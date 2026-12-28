import WarningAmberOutlinedIcon from "@mui/icons-material/WarningAmberOutlined";
import { Box, Typography } from "@mui/material";
import { FC } from "react";

import { useTranslation } from "hooks/useTranslation";

export const ModelRuleBreachNotice: FC = () => {
  const { t } = useTranslation();

  return (
    <Box display="flex" alignItems="center" gap="4px" color="error.main">
      <WarningAmberOutlinedIcon fontSize="small" />
      <Typography variant="body2" color="error">
        {t("entity.modelRuleBreach")}
      </Typography>
    </Box>
  );
};
