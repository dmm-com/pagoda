import AddIcon from "@mui/icons-material/Add";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import {
  Box,
  Button,
  Container,
  IconButton,
  Table,
  TableBody,
  TableCell,
  TableHead,
  Typography,
} from "@mui/material";
import { useSnackbar } from "notistack";
import { FC, Suspense } from "react";
import { Link } from "react-router";

import { Confirmable } from "components/common/Confirmable";
import { Loading } from "components/common/Loading";
import { PaginationFooter } from "components/common/PaginationFooter";
import {
  HeaderTableCell,
  HeaderTableRow,
  StyledTableRow,
} from "components/common/Table";
import { usePage } from "hooks/usePage";
import { usePagodaSWR } from "hooks/usePagodaSWR";
import { useTranslation } from "hooks/useTranslation";
import { translate } from "i18n/config";
import { aironeApiClient } from "repository/AironeApiClient";
import { editModelRulePath, newModelRulePath } from "routes/Routes";
import { EntityListParam } from "services/Constants";
import { ServerContext } from "services/ServerContext";

const ModelRuleListContent: FC = () => {
  const { t } = useTranslation();
  const { enqueueSnackbar } = useSnackbar();
  const { page, changePage } = usePage();
  const isReadonly = ServerContext.getInstance()?.user?.isReadonly ?? false;

  const { data: rules, mutate: refreshRules } = usePagodaSWR(
    ["modelRules", page],
    () => aironeApiClient.getModelRules(page),
    { suspense: true },
  );

  const handleDelete = async (ruleId: number) => {
    try {
      await aironeApiClient.deleteModelRule(ruleId);
      enqueueSnackbar(translate("modelRule.list.deleteSuccess"), {
        variant: "success",
      });
      refreshRules();
    } catch {
      enqueueSnackbar(translate("modelRule.list.deleteFailed"), {
        variant: "error",
      });
    }
  };

  return (
    <Container>
      <Box display="flex" justifyContent="flex-end" mb="16px">
        <Button
          variant="contained"
          color="secondary"
          component={Link}
          to={newModelRulePath()}
          sx={{
            height: "48px",
            borderRadius: "24px",
            whiteSpace: "nowrap",
            flexShrink: 0,
          }}
          disabled={isReadonly}
        >
          <AddIcon />
          {t("modelRule.list.createButton")}
        </Button>
      </Box>

      {rules.results.length === 0 ? (
        <Typography color="textSecondary">
          {t("modelRule.list.empty")}
        </Typography>
      ) : (
        <Table>
          <TableHead>
            <HeaderTableRow>
              <HeaderTableCell>
                {t("modelRule.list.column.name")}
              </HeaderTableCell>
              <HeaderTableCell>
                {t("modelRule.list.column.note")}
              </HeaderTableCell>
              <HeaderTableCell>
                {t("modelRule.list.column.attributes")}
              </HeaderTableCell>
              <HeaderTableCell>
                {t("modelRule.list.column.actions")}
              </HeaderTableCell>
            </HeaderTableRow>
          </TableHead>
          <TableBody>
            {rules.results.map((rule) => (
              <StyledTableRow key={rule.id}>
                <TableCell>{rule.name}</TableCell>
                <TableCell>{rule.note}</TableCell>
                <TableCell>{rule.attributes?.length ?? 0}</TableCell>
                <TableCell>
                  <IconButton
                    component={Link}
                    to={editModelRulePath(rule.id)}
                    aria-label={t("modelRule.list.edit")}
                    disabled={isReadonly}
                  >
                    <EditOutlinedIcon />
                  </IconButton>
                  <Confirmable
                    componentGenerator={(handleOpen) => (
                      <IconButton
                        onClick={handleOpen}
                        aria-label={t("modelRule.list.delete")}
                        disabled={isReadonly}
                      >
                        <DeleteOutlineIcon />
                      </IconButton>
                    )}
                    dialogTitle={t("modelRule.list.confirmDelete")}
                    onClickYes={() => handleDelete(rule.id)}
                  />
                </TableCell>
              </StyledTableRow>
            ))}
          </TableBody>
        </Table>
      )}

      <PaginationFooter
        count={rules.count ?? 0}
        maxRowCount={EntityListParam.MAX_ROW_COUNT}
        page={page}
        changePage={changePage}
      />
    </Container>
  );
};

export const ModelRuleList: FC = () => {
  return (
    <Suspense fallback={<Loading />}>
      <ModelRuleListContent />
    </Suspense>
  );
};
