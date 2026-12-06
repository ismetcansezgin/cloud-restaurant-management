import { useEffect } from "react";
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useNavigate,
} from "react-router-dom";
import { AppShell } from "@/components/AppShell";
import { QrShell } from "@/components/QrShell";
import { registerUnauthorizedHandler } from "@/lib/apiClient";
import { getAuthenticatedUser, getRoleHomeRoute } from "@/lib/auth";
import { LoginPage } from "@/pages/LoginPage";
import {
  CashierView,
  KdsView,
  ManagerView,
  QrOrderView,
  WaiterView,
} from "@/pages/RouteViews";

function RootRedirect() {
  const user = getAuthenticatedUser();
  if (!user) {
    return <Navigate to="/login" replace />;
  }
  return <Navigate to={getRoleHomeRoute(user.role)} replace />;
}

function AppRoutes() {
  const navigate = useNavigate();

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      navigate("/login", { replace: true });
    });
    return () => registerUnauthorizedHandler(null);
  }, [navigate]);

  return (
    <Routes>
      <Route element={<QrShell />}>
        <Route path="/qr/:token" element={<QrOrderView />} />
      </Route>
      <Route element={<AppShell />}>
        <Route path="/" element={<RootRedirect />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/waiter" element={<WaiterView />} />
        <Route path="/kds" element={<KdsView />} />
        <Route path="/cashier" element={<CashierView />} />
        <Route path="/manager" element={<ManagerView />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <AppRoutes />
    </BrowserRouter>
  );
}

export default App;
