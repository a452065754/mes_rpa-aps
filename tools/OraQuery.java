import java.sql.*;
import java.util.Locale;

/** 只读查询 MES Oracle 11g 的小工具（调研用）。仅允许 SELECT / WITH。 */
public class OraQuery {
    public static void main(String[] args) throws Exception {
        if (args.length == 0) {
            System.err.println("usage: java -cp ojdbc6.jar;classes OraQuery \"SELECT ...\"");
            System.exit(2);
        }
        String sql = args[0].trim();
        if (sql.endsWith(";")) sql = sql.substring(0, sql.length() - 1).trim();
        String upper = sql.toUpperCase(Locale.ROOT);
        if (!upper.startsWith("SELECT") && !upper.startsWith("WITH")) {
            System.err.println("安全限制：只允许 SELECT / WITH");
            System.exit(2);
        }
        String host = System.getenv().getOrDefault("MES_ORACLE_HOST", "192.168.0.28");
        String port = System.getenv().getOrDefault("MES_ORACLE_PORT", "1521");
        String svc = System.getenv().getOrDefault("MES_ORACLE_SERVICE", "ORCL");
        String user = System.getenv().getOrDefault("MES_ORACLE_USER", "");
        String pass = System.getenv().getOrDefault("MES_ORACLE_PASS", "");
        String url = "jdbc:oracle:thin:@" + host + ":" + port + ":" + svc;
        Class.forName("oracle.jdbc.OracleDriver");
        Connection con = DriverManager.getConnection(url, user, pass);
        try {
            Statement st = con.createStatement();
            ResultSet rs = st.executeQuery(sql);
            ResultSetMetaData md = rs.getMetaData();
            int n = md.getColumnCount();
            StringBuilder head = new StringBuilder();
            for (int i = 1; i <= n; i++) head.append(i > 1 ? "\t" : "").append(md.getColumnLabel(i));
            System.out.println(head);
            int count = 0;
            while (rs.next()) {
                StringBuilder line = new StringBuilder();
                for (int i = 1; i <= n; i++) {
                    Object v = rs.getObject(i);
                    if (i > 1) line.append('\t');
                    line.append(v == null ? "NULL" : String.valueOf(v).replace('\t', ' ').replace('\n', ' '));
                }
                System.out.println(line);
                count++;
                if (count >= 100000) { System.out.println("-- truncated at 100000 rows"); break; }
            }
            System.out.println("-- rows: " + count);
        } finally {
            con.close();
        }
    }
}
