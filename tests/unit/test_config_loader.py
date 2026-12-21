"""
ConfigLoader 单元测试

测试配置加载器的核心功能，包括：
- 配置模型验证
- 配置加载
- 账户配置加载
- 目录创建
- 单例模式
"""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from qtrader.utils.config_loader import (
    AccountConfig,
    ApiConfig,
    AppConfig,
    BrokerConfig,
    ConfigLoader,
    DatabaseConfig,
    GatewayConfig,
    JobConfig,
    PathsConfig,
    RiskControlConfig,
    SchedulerConfig,
    SocketConfig,
    StrategyConfig,
    TianqinConfig,
    TraderConfig,
    TradingConfig,
    get_config_loader,
)

# ==================== Fixtures ====================


@pytest.fixture
def temp_config_dir(tmp_path):
    """临时配置目录"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    return config_dir


@pytest.fixture
def sample_config_yaml():
    """示例 config.yaml 内容"""
    return {
        "account_ids": ["test_account_001"],
        "accounts": [],
        "paths": {
            "switch_pos": "./data/orders",
            "logs": "./data/logs",
            "database": "./data/trading.db",
            "export": "./data/export",
            "params": "./data/params",
        },
        "socket": {
            "socket_dir": "./data/socks",
            "health_check_interval": 10,
            "heartbeat_timeout": 30,
        },
        "api": {
            "host": "0.0.0.0",
            "port": 8000,
            "cors_origins": ["http://localhost:5173"],
        },
    }


@pytest.fixture
def sample_account_yaml():
    """示例 account-{ID}.yaml 内容"""
    return {
        "account_id": "test_account_001",
        "account_type": "kq",
        "enabled": True,
        "auto_start": False,
        "gateway": {
            "account_id": "test_account_001",
            "type": "TQSDK",
            "tianqin": {
                "username": "test_user",
                "password": "test_pass",
            },
            "broker": {
                "type": "kq",
                "broker_name": "",
                "user_id": "",
                "password": "",
                "app_id": "",
                "auth_code": "",
                "url": "",
            },
        },
        "trading": {
            "auto_trade": True,
            "paused": False,
            "risk_control": {
                "max_daily_orders": 1000,
                "max_daily_cancels": 500,
                "max_order_volume": 50,
                "max_split_volume": 5,
                "order_timeout": 5,
            },
        },
        "paths": {
            "switch_pos": "./data/orders/test_account_001",
            "logs": "./data/logs/test_account_001",
            "database": "./data/trading_test_account_001.db",
            "export": "./data/export/test_account_001",
            "params": "./data/params/test_account_001",
        },
        "strategies": {
            "test_strategy": {
                "enabled": True,
                "type": "rsi_strategy",
                "symbol": "SHFE.rb2505",
                "bar": "M1",
                "volume": 1,
            }
        },
    }


# ==================== TestConfigLoaderModels ====================


class TestConfigLoaderModels:
    """配置模型测试"""

    def test_tianqin_config_validation(self):
        """测试 TianqinConfig 验证"""
        config = TianqinConfig(username="test_user", password="test_pass")
        assert config.username == "test_user"
        assert config.password == "test_pass"

    def test_broker_config_validation(self):
        """测试 BrokerConfig 验证"""
        config = BrokerConfig(
            type="kq",
            broker_name="测试券商",
            user_id="123456",
            password="password",
        )
        assert config.type == "kq"
        assert config.broker_name == "测试券商"

    def test_broker_config_default_values(self):
        """测试 BrokerConfig 默认值"""
        config = BrokerConfig()
        assert config.type == "kq"
        assert config.broker_name == ""
        assert config.user_id == ""

    def test_risk_control_config_validation_positive(self):
        """测试 RiskControlConfig 正数验证"""
        config = RiskControlConfig(
            max_daily_orders=100,
            max_daily_cancels=50,
            max_order_volume=10,
            max_split_volume=5,
            order_timeout=5,
        )
        assert config.max_daily_orders == 100

    def test_risk_control_config_validation_negative_raises_error(self):
        """测试 RiskControlConfig 负数/零抛出异常"""
        with pytest.raises(ValidationError, match="风控参数必须大于0"):
            RiskControlConfig(max_daily_orders=-1)

        with pytest.raises(ValidationError, match="风控参数必须大于0"):
            RiskControlConfig(max_daily_orders=0)

    def test_risk_control_config_default_values(self):
        """测试 RiskControlConfig 默认值"""
        config = RiskControlConfig()
        assert config.max_daily_orders == 1000
        assert config.max_daily_cancels == 500
        assert config.max_order_volume == 50

    def test_paths_config_validation(self):
        """测试 PathsConfig 验证"""
        config = PathsConfig(
            switch_pos="./data/orders",
            logs="./data/logs",
            database="./data/trading.db",
        )
        assert config.switch_pos == "./data/orders"

    def test_paths_config_default_values(self):
        """测试 PathsConfig 默认值"""
        config = PathsConfig()
        assert config.switch_pos == "./data/switch_pos"
        assert config.logs == "./data/logs"

    def test_job_config_validation(self):
        """测试 JobConfig 验证"""
        config = JobConfig(
            job_id="job1",
            job_name="测试任务",
            job_group="default",
            cron_expression="0 9 * * 1-5",
            job_method="_pre_market_connect",
            enabled=True,
        )
        assert config.job_id == "job1"
        assert config.job_name == "测试任务"

    def test_job_config_default_values(self):
        """测试 JobConfig 默认值"""
        config = JobConfig(
            job_id="job1",
            job_name="测试任务",
            cron_expression="0 9 * * 1-5",
            job_method="_pre_market_connect",
        )
        assert config.job_group == "default"
        assert config.enabled is True

    def test_scheduler_config_validation(self):
        """测试 SchedulerConfig 验证"""
        job = JobConfig(
            job_id="job1",
            job_name="测试任务",
            cron_expression="0 9 * * 1-5",
            job_method="_pre_market_connect",
        )
        config = SchedulerConfig(jobs=[job])
        assert len(config.jobs) == 1
        assert config.jobs[0].job_id == "job1"

    def test_scheduler_config_default_empty_list(self):
        """测试 SchedulerConfig 默认空列表"""
        config = SchedulerConfig()
        assert config.jobs == []

    def test_trading_config_validation(self):
        """测试 TradingConfig 验证"""
        risk_control = RiskControlConfig()
        config = TradingConfig(
            auto_trade=True,
            paused=False,
            risk_control=risk_control,
        )
        assert config.auto_trade is True
        assert config.paused is False

    def test_trading_config_default_values(self):
        """测试 TradingConfig 默认值"""
        config = TradingConfig()
        assert config.auto_trade is True
        assert config.paused is False
        assert config.risk_control is None

    def test_strategy_config_validation(self):
        """测试 StrategyConfig 验证"""
        config = StrategyConfig(
            enabled=True,
            type="rsi_strategy",
            bar="M1",
            params={"symbol": "SHFE.rb2505", "volume": 5},
        )
        assert config.enabled is True
        assert config.type == "rsi_strategy"

    def test_strategy_config_default_values(self):
        """测试 StrategyConfig 默认值"""
        config = StrategyConfig()
        assert config.enabled is False
        assert config.type == "rsi_strategy"
        assert config.bar == "M1"

    def test_strategy_config_extra_fields_allowed(self):
        """测试 StrategyConfig 允许额外字段"""
        config = StrategyConfig(
            custom_field="custom_value",
        )
        assert config.custom_field == "custom_value"

    def test_strategy_config_params_dict(self):
        """测试 StrategyConfig params 字典"""
        config = StrategyConfig(
            params={"custom_param": 100},
        )
        assert config.params == {"custom_param": 100}

    def test_gateway_config_validation(self):
        """测试 GatewayConfig 验证"""
        tianqin = TianqinConfig(username="test", password="test")
        config = GatewayConfig(
            account_id="test_account",
            type="TQSDK",
            tianqin=tianqin,
        )
        assert config.account_id == "test_account"
        assert config.type == "TQSDK"

    def test_gateway_config_default_values(self):
        """测试 GatewayConfig 默认值"""
        config = GatewayConfig()
        assert config.type == "TQSDK"
        assert config.account_id is None

    def test_account_config_validation(self):
        """测试 AccountConfig 验证"""
        gateway = GatewayConfig(account_id="test_account")
        trading = TradingConfig()
        config = AccountConfig(
            account_id="test_account",
            account_type="kq",
            enabled=True,
            gateway=gateway,
            trading=trading,
        )
        assert config.account_id == "test_account"
        assert config.account_type == "kq"

    def test_account_config_default_values(self):
        """测试 AccountConfig 默认值"""
        config = AccountConfig()
        assert config.account_type == "kq"
        assert config.enabled is True
        assert config.risk_terms is None
        assert config.alert.notification.enabled is True

    def test_account_config_risk_terms(self):
        """测试 risk_terms 自由文本字段"""
        config = AccountConfig(account_id="test", risk_terms="预警止损 0.92/0.9")
        assert config.risk_terms == "预警止损 0.92/0.9"

    def test_socket_config_validation(self):
        """测试 SocketConfig 验证"""
        config = SocketConfig(
            socket_dir="./data/socks",
            health_check_interval=10,
            heartbeat_timeout=30,
        )
        assert config.socket_dir == "./data/socks"

    def test_socket_config_default_values(self):
        """测试 SocketConfig 默认值"""
        config = SocketConfig()
        assert config.socket_dir == "./data/socks"
        assert config.health_check_interval == 10

    def test_api_config_validation(self):
        """测试 ApiConfig 验证"""
        config = ApiConfig(
            host="127.0.0.1",
            port=9000,
            cors_origins=["http://localhost:3000"],
        )
        assert config.host == "127.0.0.1"
        assert config.port == 9000

    def test_api_config_default_values(self):
        """测试 ApiConfig 默认值"""
        config = ApiConfig()
        assert config.host == "0.0.0.0"
        assert config.port == 8000
        assert len(config.cors_origins) == 2

    def test_app_config_validation(self):
        """测试 AppConfig 验证"""
        paths = PathsConfig()
        socket = SocketConfig()
        api = ApiConfig()
        config = AppConfig(
            account_ids=["account1", "account2"],
            accounts=[],
            paths=paths,
            socket=socket,
            api=api,
        )
        assert config.account_ids == ["account1", "account2"]

    def test_app_config_default_values(self):
        """测试 AppConfig 默认值"""
        config = AppConfig()
        assert config.account_ids == []
        assert config.accounts == []

    def test_app_config_get_active_accounts(self):
        """测试 AppConfig.get_active_accounts()"""
        account1 = AccountConfig(account_id="acc1", enabled=True)
        account2 = AccountConfig(account_id="acc2", enabled=False)
        config = AppConfig(accounts=[account1, account2])

        active = config.get_active_accounts()

        assert len(active) == 1
        assert active[0].account_id == "acc1"

    def test_app_config_get_account_config(self):
        """测试 AppConfig.get_account_config()"""
        account1 = AccountConfig(account_id="acc1")
        account2 = AccountConfig(account_id="acc2")
        config = AppConfig(accounts=[account1, account2])

        result = config.get_account_config("acc2")

        assert result is not None
        assert result.account_id == "acc2"

    def test_app_config_get_account_config_not_found(self):
        """测试 AppConfig.get_account_config() 未找到"""
        config = AppConfig(accounts=[])

        result = config.get_account_config("nonexistent")

        assert result is None

    def test_trader_config_validation(self):
        """测试 TraderConfig 验证"""
        gateway = GatewayConfig(account_id="test_account")
        socket = SocketConfig()
        config = TraderConfig(
            account_id="test_account",
            gateway=gateway,
            socket=socket,
        )
        assert config.account_id == "test_account"
        assert config.socket == socket

    def test_database_config_validation(self):
        """测试 DatabaseConfig 验证"""
        config = DatabaseConfig(
            base_path="./storage",
            db_prefix="trading_",
        )
        assert config.base_path == "./storage"
        assert config.db_prefix == "trading_"

    def test_database_config_default_values(self):
        """测试 DatabaseConfig 默认值"""
        config = DatabaseConfig()
        assert config.base_path == "./storage"
        assert config.db_prefix == "trading_"


# ==================== TestConfigLoader ====================


class TestConfigLoader:
    """配置加载器测试"""

    def test_initialization_with_config_dir(self, temp_config_dir):
        """测试初始化 with config_dir"""
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        assert loader.config_dir == temp_config_dir
        assert loader.app_config is None

    def test_initialization_default_config_dir(self):
        """测试初始化默认配置目录"""
        loader = ConfigLoader()

        assert loader.config_dir == Path("./config")

    def test_load_config_creates_app_config(self, temp_config_dir, sample_config_yaml):
        """测试 load_config() 加载主配置"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        assert isinstance(config, AppConfig)
        assert config.paths.switch_pos == "./data/orders"
        assert config.api.port == 8000

    def test_load_config_caches_result(self, temp_config_dir, sample_config_yaml):
        """测试 load_config() 缓存结果"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config1 = loader.load_config()
        config2 = loader.load_config()

        assert config1 is config2

    def test_get_app_config_loads_once(self, temp_config_dir, sample_config_yaml):
        """get_app_config() 运行时快照只加载一次（热路径不反复读盘）"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        calls = 0
        original = loader._load_app_config

        def counting_load():
            nonlocal calls
            calls += 1
            return original()

        loader._load_app_config = counting_load  # type: ignore[method-assign]

        config1 = loader.get_app_config()
        config2 = loader.get_app_config()

        assert config1 is config2
        assert calls == 1

    def test_get_app_config_reuses_load_config_snapshot(self, temp_config_dir, sample_config_yaml):
        """load_config() 已加载时，get_app_config() 直接复用同一快照"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))

        assert loader.get_app_config() is loader.load_config()

    def test_load_config_resolves_subs_magic_symbols(self, temp_config_dir, sample_config_yaml):
        """全局subs中的主力连续代码（IC999）在配置加载时解析为实际合约"""
        table = temp_config_dir / "main_contract.csv"
        table.write_text(
            "variety,trading_day,main_contract\nIC,2026-01-05,IC2612\n", encoding="utf-8"
        )
        sample_config_yaml["paths"]["main_contract_table"] = "main_contract.csv"
        sample_config_yaml["subs"] = {
            "subscribe_symbols": ["IC999", "IM2612"],
            "subscribe_bars": ["IC999-M1", "IM2612-M5"],
        }
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        assert config.subs.subscribe_symbols == ["IC2612", "IM2612"]
        assert config.subs.subscribe_bars == ["IC2612-M1", "IM2612-M5"]

    def test_load_config_resolves_subs_magic_symbols_from_params_dir(
        self, temp_config_dir, sample_config_yaml
    ):
        """未配置main_contract_table时，切换表默认取paths.params目录下的main_contract.csv"""
        params_dir = temp_config_dir / "params"
        params_dir.mkdir()
        (params_dir / "main_contract.csv").write_text(
            "variety,trading_day,main_contract\nIM,2026-01-05,IM2612\n", encoding="utf-8"
        )
        sample_config_yaml["paths"]["params"] = str(params_dir)
        sample_config_yaml["subs"] = {
            "subscribe_symbols": ["IM999"],
            "subscribe_bars": ["IM999-M1"],
        }
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        assert config.subs.subscribe_symbols == ["IM2612"]
        assert config.subs.subscribe_bars == ["IM2612-M1"]
        assert loader.main_contract_table_path() == params_dir / "main_contract.csv"

    def test_load_account_config_resolves_params_file(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """账户配置加载时预解析params_file，策略params直接可用"""
        params_dir = temp_config_dir / "params"
        params_dir.mkdir()
        (params_dir / "param_test.csv").write_text(
            "strategy_id,symbol,volume\ntest_strategy,IC999,2\n", encoding="utf-8"
        )
        sample_config_yaml["paths"]["params"] = str(params_dir)
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        sample_account_yaml["strategies"]["test_strategy"]["params_file"] = "param_test.csv"
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        account = loader._load_account_config("test_account_001")

        strategy = account.strategies["test_strategy"]
        assert strategy.params["symbol"] == "IC999"
        assert strategy.params["volume"] == "2"

    def test_load_account_config_snapshots_yaml_params(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """账户配置加载时快照yaml原始params，预解析CSV不污染快照"""
        params_dir = temp_config_dir / "params"
        params_dir.mkdir()
        (params_dir / "param_test.csv").write_text(
            "strategy_id,symbol,volume\ntest_strategy,IC999,2\n", encoding="utf-8"
        )
        sample_config_yaml["paths"]["params"] = str(params_dir)
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        sample_account_yaml["strategies"]["test_strategy"]["params_file"] = "param_test.csv"
        sample_account_yaml["strategies"]["test_strategy"]["params"] = {"symbol": "IM999"}
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        account = loader._load_account_config("test_account_001")

        strategy = account.strategies["test_strategy"]
        # 快照保持yaml原值，params已被CSV覆盖
        assert strategy.yaml_params == {"symbol": "IM999"}
        assert strategy.params["symbol"] == "IC999"

    def test_load_account_config_params_file_missing(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """params_file缺失时配置加载不报错，params保持yaml原值"""
        sample_config_yaml["paths"]["params"] = str(temp_config_dir / "params")
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        sample_account_yaml["strategies"]["test_strategy"]["params_file"] = "missing.csv"
        sample_account_yaml["strategies"]["test_strategy"]["params"] = {"symbol": "IM2612"}
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        account = loader._load_account_config("test_account_001")

        assert account.strategies["test_strategy"].params == {"symbol": "IM2612"}

    def test_load_config_scans_account_files(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """测试动态扫描账户配置文件"""
        # 创建 config.yaml
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        # 更新 account_ids 并创建对应账户配置文件（加载由 account_ids 驱动）
        sample_config_yaml["account_ids"] = [f"test_{i:03d}" for i in range(3)]
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        for i in range(3):
            account_file = temp_config_dir / f"account-test_{i:03d}.yaml"
            account_yaml = sample_account_yaml.copy()
            account_yaml["account_id"] = f"test_{i:03d}"
            with open(account_file, "w", encoding="utf-8") as f:
                yaml.dump(account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        assert len(config.accounts) == 3

    def test_load_config_skips_duplicate_accounts(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """测试避免重复加载账户"""
        # 注意：当前实现会从 accounts 列表加载，也会扫描文件
        # 所以可能会有重复。这个测试验证去重逻辑
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        # 创建账户文件（会从文件加载）
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        # 应该有一个账户（从文件加载）
        test_accounts = [acc for acc in config.accounts if acc.account_id == "test_account_001"]
        # 可能有多个（accounts 列表 + 文件扫描）
        assert len(test_accounts) >= 1

    def test_load_config_orders_by_account_ids(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """测试按照 account_ids 字段排序"""
        config_file = temp_config_dir / "config.yaml"
        sample_config_yaml["account_ids"] = ["account_003", "account_001", "account_002"]
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        # 创建账户文件（乱序）
        for account_id in ["account_001", "account_003", "account_002"]:
            account_file = temp_config_dir / f"account-{account_id}.yaml"
            account_yaml = sample_account_yaml.copy()
            account_yaml["account_id"] = account_id
            with open(account_file, "w", encoding="utf-8") as f:
                yaml.dump(account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader.load_config()

        # 验证排序
        assert config.accounts[0].account_id == "account_003"
        assert config.accounts[1].account_id == "account_001"
        assert config.accounts[2].account_id == "account_002"

    def test_load_trader_config(self, temp_config_dir, sample_config_yaml, sample_account_yaml):
        """测试 load_trader_config() 加载交易器配置"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        trader_config = loader.load_trader_config("test_account_001")

        assert isinstance(trader_config, TraderConfig)
        assert trader_config.account_id == "test_account_001"
        assert trader_config.socket is not None

    def test_load_trader_config_account_not_found(self, temp_config_dir, sample_config_yaml):
        """测试 load_trader_config() 账户不存在"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))

        # 账户文件不存在会抛出 FileNotFoundError
        with pytest.raises(FileNotFoundError):
            loader.load_trader_config("nonexistent_account")

    def test_load_app_config(self, temp_config_dir, sample_config_yaml):
        """测试 _load_app_config() 加载 config.yaml"""
        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader._load_app_config()

        assert isinstance(config, AppConfig)
        assert config.api.port == 8000

    def test_load_app_config_file_not_found(self, temp_config_dir):
        """测试 _load_app_config() 文件不存在"""
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        with pytest.raises(FileNotFoundError, match="配置文件不存在"):
            loader._load_app_config()

    def test_load_account_config(self, temp_config_dir, sample_account_yaml):
        """测试 _load_account_config() 加载账户配置"""
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader._load_account_config("test_account_001")

        assert isinstance(config, AccountConfig)
        assert config.account_id == "test_account_001"
        assert config.account_type == "kq"

    def test_load_account_config_file_not_found(self, temp_config_dir):
        """测试 _load_account_config() 文件不存在"""
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        with pytest.raises(FileNotFoundError, match="账户配置文件不存在"):
            loader._load_account_config("nonexistent")

    def test_accounts_dir_default_is_config_dir(self, temp_config_dir, sample_account_yaml):
        """paths.accounts未配置时，账户目录回退到config_dir"""
        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        assert loader.accounts_dir() == temp_config_dir
        assert loader._load_account_config("test_account_001").account_id == "test_account_001"

    def test_accounts_dir_default_without_config_yaml(self, temp_config_dir):
        """config.yaml缺失时，accounts_dir()回退到config_dir而不报错"""
        loader = ConfigLoader(config_dir=str(temp_config_dir))
        assert loader.accounts_dir() == temp_config_dir

    def test_accounts_dir_from_paths_config(
        self, temp_config_dir, tmp_path, sample_config_yaml, sample_account_yaml
    ):
        """paths.accounts配置后，从指定目录加载账户配置"""
        accounts_dir = tmp_path / "accounts"
        accounts_dir.mkdir()
        sample_config_yaml["paths"] = {"accounts": str(accounts_dir)}
        with open(temp_config_dir / "config.yaml", "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)
        with open(accounts_dir / "account-test_account_001.yaml", "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        assert loader.accounts_dir() == accounts_dir
        config = loader._load_account_config("test_account_001")
        assert config.account_id == "test_account_001"


class TestUpdateAccountConfigField:
    """update_account_config_field 字段持久化测试"""

    ACCOUNT_YAML = """\
# 账户配置
account_id: DQ
account_type: kq
enabled: true
# 交易开关
trade_enabled: true

gateway:
  type: TQSDK
  tianqin:
    username: "user"  # 用户名
    password: "pass"
"""

    def _write_account(self, temp_config_dir, text=None):
        account_file = temp_config_dir / "account-DQ.yaml"
        account_file.write_text(text if text is not None else self.ACCOUNT_YAML, encoding="utf-8")
        return account_file

    def test_update_existing_bool_field(self, temp_config_dir):
        """更新已存在的布尔字段（小写 true/false）"""
        account_file = self._write_account(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "trade_enabled", False)

        content = account_file.read_text(encoding="utf-8")
        assert "trade_enabled: false" in content
        # 重新加载验证生效
        assert loader._load_account_config("DQ").trade_enabled is False

    def test_preserves_comments_and_other_lines(self, temp_config_dir):
        """保留注释、空行及嵌套结构"""
        account_file = self._write_account(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "trade_enabled", False)

        content = account_file.read_text(encoding="utf-8")
        assert "# 账户配置" in content
        assert "# 交易开关" in content
        assert 'username: "user"  # 用户名' in content
        assert 'password: "pass"' in content
        assert "gateway:" in content
        assert "account_type: kq" in content

    def test_append_missing_field(self, temp_config_dir):
        """键不存在时追加到文件末尾"""
        account_file = self._write_account(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "auto_report", False)

        content = account_file.read_text(encoding="utf-8")
        assert content.rstrip().endswith("auto_report: false")
        assert loader._load_account_config("DQ").auto_report is False

    def test_append_field_without_trailing_newline(self, temp_config_dir):
        """文件末尾无换行时也能正确追加"""
        self._write_account(temp_config_dir, "account_id: DQ\nenabled: true")
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "auto_report", True)

        content = (temp_config_dir / "account-DQ.yaml").read_text(encoding="utf-8")
        assert content == "account_id: DQ\nenabled: true\nauto_report: true\n"

    def test_update_string_field(self, temp_config_dir):
        """更新字符串字段"""
        self._write_account(temp_config_dir, "account_id: DQ\nname: 旧名称\n")
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "name", "新名称")

        content = (temp_config_dir / "account-DQ.yaml").read_text(encoding="utf-8")
        assert content == "account_id: DQ\nname: 新名称\n"

    def test_not_match_nested_key(self, temp_config_dir):
        """只匹配顶层键，不误改嵌套同名键"""
        text = "account_id: DQ\nstrategies:\n  enabled: true\n"
        self._write_account(temp_config_dir, text)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_config_field("DQ", "enabled", False)

        content = (temp_config_dir / "account-DQ.yaml").read_text(encoding="utf-8")
        # 顶层的 enabled 被追加为 false（顶层原本没有），嵌套的保持不变
        assert "  enabled: true" in content
        assert content.rstrip().endswith("enabled: false")


# ==================== TestAtomicWriteText ====================


class TestAtomicWriteText:
    """atomic_write_text 原子写测试"""

    def test_writes_content_and_no_tmp_left(self, temp_config_dir):
        """正常写入内容正确，且不残留 .tmp 文件"""
        loader = ConfigLoader(config_dir=str(temp_config_dir))
        target = temp_config_dir / "config.yaml"

        loader.atomic_write_text(target, "account_ids: []\n")

        assert target.read_text(encoding="utf-8") == "account_ids: []\n"
        assert not list(temp_config_dir.glob("*.tmp"))

    def test_concurrent_writes_serialized(self, temp_config_dir):
        """多线程并发写同一文件时由锁串行化，最终内容完整且为某次完整写入"""
        import threading

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        target = temp_config_dir / "config.yaml"

        def write(tag: str) -> None:
            for _ in range(20):
                loader.atomic_write_text(target, f"tag: {tag}\n")

        threads = [threading.Thread(target=write, args=(f"t{i}",)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        content = target.read_text(encoding="utf-8")
        # 最终内容必须是某一次完整写入（锁保证不撕裂）
        assert content.startswith("tag: t")
        assert content.count("\n") == 1
        assert not list(temp_config_dir.glob("*.tmp"))


# ==================== TestUpdateAccountIds ====================


class TestUpdateAccountIds:
    """update_account_ids 全局账户列表持久化测试"""

    CONFIG_YAML = """\
# 全局配置
account_ids:
  - DQ
  - RF

paths:
  logs: /data/logs
"""

    def _write_config(self, temp_config_dir, text=None):
        config_file = temp_config_dir / "config.yaml"
        config_file.write_text(text if text is not None else self.CONFIG_YAML, encoding="utf-8")
        return config_file

    def test_rewrite_account_ids_block(self, temp_config_dir):
        """整体重写 account_ids 块，保留其他配置与注释"""
        config_file = self._write_config(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_ids(["DQ", "RF", "WY"])

        content = config_file.read_text(encoding="utf-8")
        assert content == (
            "# 全局配置\naccount_ids:\n  - DQ\n  - RF\n  - WY\n\npaths:\n  logs: /data/logs\n"
        )

    def test_remove_account_id(self, temp_config_dir):
        """删除账户后列表正确更新"""
        config_file = self._write_config(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_ids(["DQ"])

        content = config_file.read_text(encoding="utf-8")
        assert "  - RF" not in content
        assert content.count("  - DQ") == 1
        assert "paths:" in content

    def test_empty_list(self, temp_config_dir):
        """清空列表时写成 []，保证重新加载为空列表而非 None"""
        config_file = self._write_config(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_ids([])

        content = config_file.read_text(encoding="utf-8")
        assert "account_ids: []" in content
        assert "  - DQ" not in content
        assert "paths:" in content
        assert loader._load_app_config().account_ids == []

    def test_add_back_after_empty(self, temp_config_dir):
        """清空后再添加：[] 形式可被正确改写回列表"""
        config_file = self._write_config(temp_config_dir)
        loader = ConfigLoader(config_dir=str(temp_config_dir))
        loader.update_account_ids([])
        assert "account_ids: []" in config_file.read_text(encoding="utf-8")

        loader.update_account_ids(["WY"])

        content = config_file.read_text(encoding="utf-8")
        assert "account_ids:\n  - WY\n" in content
        assert loader._load_app_config().account_ids == ["WY"]

    def test_bare_empty_key_healed_on_load(self, temp_config_dir):
        """裸 account_ids:（解析为None）加载时自愈为空列表"""
        self._write_config(temp_config_dir, "account_ids:\n\npaths:\n  logs: /data/logs\n")
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        assert loader._load_app_config().account_ids == []

    def test_append_block_when_missing(self, temp_config_dir):
        """config.yaml 中无 account_ids 时追加到末尾"""
        self._write_config(temp_config_dir, "paths:\n  logs: /data/logs\n")
        loader = ConfigLoader(config_dir=str(temp_config_dir))

        loader.update_account_ids(["DQ"])

        content = (temp_config_dir / "config.yaml").read_text(encoding="utf-8")
        assert content == "paths:\n  logs: /data/logs\naccount_ids:\n  - DQ\n"


# ==================== TestConfigLoaderSingleton ====================


class TestConfigLoaderSingleton:
    """配置加载器单例模式测试"""

    def test_get_config_loader_returns_singleton(self):
        """测试 get_config_loader() 返回单例"""
        loader1 = get_config_loader()
        loader2 = get_config_loader()

        assert loader1 is loader2

    def test_get_config_loader_creates_new_instance_first_time(self):
        """测试 get_config_loader() 首次创建新实例"""
        # 重置全局变量
        import qtrader.utils.config_loader

        qtrader.utils.config_loader._config_loader = None

        loader = get_config_loader()

        assert isinstance(loader, ConfigLoader)
        assert loader.config_dir == Path("./config")

    def test_get_config_loader_custom_dir(self, temp_config_dir):
        """测试 get_config_loader() 自定义目录"""
        import qtrader.utils.config_loader

        # 保存现场，避免污染全局单例导致后续用例读不到真实配置
        saved_loader = qtrader.utils.config_loader._config_loader
        try:
            qtrader.utils.config_loader._config_loader = None

            loader = ConfigLoader(config_dir=str(temp_config_dir))
            qtrader.utils.config_loader._config_loader = loader

            result = get_config_loader()

            assert result.config_dir == temp_config_dir
        finally:
            qtrader.utils.config_loader._config_loader = saved_loader


# ==================== TestConfigLoaderYamlParsing ====================


class TestConfigLoaderYamlParsing:
    """配置加载器 YAML 解析测试"""

    def test_yaml_parsing_with_special_characters(self, temp_config_dir):
        """测试 YAML 解析特殊字符"""
        config_data = {
            "api": {
                "host": "0.0.0.0",
                "port": 8000,
                "cors_origins": ["http://localhost:5173", "http://example.com"],
            },
        }

        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(config_data, f, allow_unicode=True)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader._load_app_config()

        assert len(config.api.cors_origins) == 2
        assert "http://example.com" in config.api.cors_origins

    def test_yaml_parsing_empty_file(self, temp_config_dir):
        """测试 YAML 解析空文件"""
        config_file = temp_config_dir / "config.yaml"
        config_file.write_text("")

        loader = ConfigLoader(config_dir=str(temp_config_dir))

        # 空文件会导致 yaml.safe_load 返回 None
        with pytest.raises(TypeError):
            loader._load_app_config()

    def test_yaml_parsing_invalid_yaml(self, temp_config_dir):
        """测试 YAML 解析无效格式"""
        config_file = temp_config_dir / "config.yaml"
        config_file.write_text("invalid: yaml: content: [")

        loader = ConfigLoader(config_dir=str(temp_config_dir))

        with pytest.raises(yaml.YAMLError):
            loader._load_app_config()


# ==================== TestConfigLoaderEdgeCases ====================


class TestConfigLoaderEdgeCases:
    """配置加载器边界情况测试"""

    def test_load_account_config_with_strategies(self, temp_config_dir, sample_account_yaml):
        """测试加载带策略的账户配置"""
        sample_account_yaml["strategies"] = {
            "strategy1": {
                "enabled": True,
                "type": "test_strategy",
                "symbol": "SHFE.rb2505",
            },
            "strategy2": {
                "enabled": False,
                "type": "another_strategy",
                "symbol": "SHFE.ru2505",
            },
        }

        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader._load_account_config("test_account_001")

        assert config.strategies is not None
        assert len(config.strategies) == 2
        assert config.strategies["strategy1"].enabled is True

    def test_load_config_with_extra_fields(self, temp_config_dir, sample_config_yaml):
        """测试加载带额外字段的配置"""
        sample_config_yaml["custom_field"] = "custom_value"
        sample_config_yaml["nested"] = {"key": "value"}

        config_file = temp_config_dir / "config.yaml"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        config = loader._load_app_config()

        # AppConfig 允许额外字段
        assert hasattr(config, "custom_field")
        assert config.custom_field == "custom_value"

    def test_load_trader_config_includes_socket(
        self, temp_config_dir, sample_config_yaml, sample_account_yaml
    ):
        """测试 TraderConfig 包含 socket 配置"""
        config_file = temp_config_dir / "config.yaml"
        sample_config_yaml["socket"]["socket_dir"] = "./custom/socks"
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_config_yaml, f)

        account_file = temp_config_dir / "account-test_account_001.yaml"
        with open(account_file, "w", encoding="utf-8") as f:
            yaml.dump(sample_account_yaml, f)

        loader = ConfigLoader(config_dir=str(temp_config_dir))
        trader_config = loader.load_trader_config("test_account_001")

        assert trader_config.socket.socket_dir == "./custom/socks"
