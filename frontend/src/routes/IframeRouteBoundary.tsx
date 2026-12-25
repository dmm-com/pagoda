import { FC, useEffect } from "react";
import { Outlet } from "react-router";

import { clearStorageAccessReactivationMarker } from "../services/iframeStorageAccess";

export const IframeRouteBoundary: FC = () => {
  useEffect(() => {
    clearStorageAccessReactivationMarker();
  }, []);

  return <Outlet />;
};
