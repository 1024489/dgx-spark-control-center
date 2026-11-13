import Foundation

/// 可迁移的匿名运行目标；不携带源环境身份、文本或连接信息。
public struct ModeTransferTemplate {
    public static let maximumBytes = 128 * 1024
    public struct Target: Identifiable {
        public let id: Int
        public let driver: String
        public let isProtected: Bool
        public let state: String
        public let devices: [Int]
        public let primaryDevice: Int
    }
    public let deviceCount: Int
    public let targets: [Target]

    public init(data: Data) throws {
        guard data.count <= Self.maximumBytes else { throw ValidationError("模式模板超过128KiB") }
        let value = try JSONDecoder().decode(RPCValue.self, from: data)
        guard case let .object(raw) = value, Set(raw.keys) == ["format","version","device_count","targets"],
              raw["format"] == .string("sparkmanager.mode-template"), raw["version"] == .int(1),
              case let .int(count)? = raw["device_count"], (1...32).contains(count),
              case let .array(items)? = raw["targets"], (1...128).contains(items.count) else {
            throw ValidationError("模式模板格式、版本或数量不受支持")
        }
        deviceCount = count
        targets = try items.enumerated().map { index, value in
            guard case let .object(item) = value, Set(item.keys) == ["slot","driver","protected","state","devices","primary_device"],
                  item["slot"] == .int(index+1), case let .string(driver)? = item["driver"],
                  ["legacy_engine","legacy_video","legacy_route","observe"].contains(driver),
                  case let .bool(isProtected)? = item["protected"], case let .string(state)? = item["state"],
                  ["running","stopped"].contains(state), !(isProtected && state == "stopped"),
                  case let .array(devices)? = item["devices"], !devices.isEmpty, devices.count <= count,
                  case let .int(primary)? = item["primary_device"] else {
                throw ValidationError("模式模板服务字段、保护约束或参与设备无效")
            }
            let slots = try devices.map { value -> Int in
                guard case let .int(slot) = value, (1...count).contains(slot) else { throw ValidationError("模式模板设备槽位无效") }
                return slot
            }
            guard Set(slots).count == slots.count, slots.contains(primary) else { throw ValidationError("模式模板设备槽位重复或主节点不在参与范围") }
            return Target(id:index+1,driver:driver,isProtected:isProtected,state:state,devices:slots.sorted(),primaryDevice:primary)
        }
    }

    public init(exporting mode: ModeRevision, catalog: ServiceCatalog) throws {
        try mode.validateEditable()
        guard let revision = catalog.registryRevision, mode.catalogRevision == revision else {
            throw ValidationError("导出前须将模式绑定当前登记目录，避免使用已变化的服务信息")
        }
        // 名称和说明不参与匿名导出；只校验已登记目标及其当前能力。
        _ = try ModeDraft(name:"匿名模板",description:"",scope:mode.scope,desired:mode.desired).parameters(editing:nil,catalog:catalog)
        let devices = Dictionary(uniqueKeysWithValues: mode.scope.sorted().enumerated().map { ($0.element,$0.offset+1) })
        let items: [RPCValue] = try mode.desired.keys.sorted().enumerated().map { index, id in
            guard let service = catalog.services[id], let driver = service.driver, let primary = devices[service.node], service.members[service.node] != nil else { throw ValidationError("源服务缺少已知类型或主节点，不能导出完整目标关系") }
            let slots = try service.members.keys.map { node -> Int in
                guard let slot = devices[node] else { throw ValidationError("源服务参与节点超出模式范围") }
                return slot
            }.sorted()
            return .object(["slot":.int(index+1),"driver":.string(driver),"protected":.bool(service.protected),
                            "state":.string(mode.desired[id]!),"devices":.array(slots.map(RPCValue.int)),"primary_device":.int(primary)])
        }
        let raw: RPCValue = .object(["format":.string("sparkmanager.mode-template"),"version":.int(1),
                                    "device_count":.int(mode.scope.count),"targets":.array(items)])
        try self.init(data:JSONEncoder().encode(raw))
    }

    public func encoded() throws -> Data {
        let items = targets.map { target in RPCValue.object(["slot":.int(target.id),"driver":.string(target.driver),
            "protected":.bool(target.isProtected),"state":.string(target.state),"devices":.array(target.devices.map(RPCValue.int)),"primary_device":.int(target.primaryDevice)]) }
        let value: RPCValue = .object(["format":.string("sparkmanager.mode-template"),"version":.int(1),
                                      "device_count":.int(deviceCount),"targets":.array(items)])
        let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted,.sortedKeys,.withoutEscapingSlashes]
        let data = try encoder.encode(value)
        guard data.count <= Self.maximumBytes else { throw ValidationError("模式模板超过128KiB") }
        return data
    }

    public func mappedDraft(name: String, description: String, devices: [Int:String], services: [Int:String], catalog: ServiceCatalog) throws -> ModeDraft {
        guard let revision = catalog.registryRevision, (1...2_147_483_647).contains(revision) else {
            throw ValidationError("导入需要当前有效的登记目录修订")
        }
        guard Set(devices.keys) == Set(1...deviceCount), Set(devices.values).count == deviceCount,
              devices.values.allSatisfy({ catalog.nodes[$0]?.role == "spark" }),
              Set(services.keys) == Set(targets.map(\.id)), Set(services.values).count == targets.count else {
            throw ValidationError("请为每个槽位选择不同的本地Spark和服务，不能缺少或增加映射")
        }
        var desired: [String:String] = [:]
        for target in targets {
            guard let id = services[target.id], let service = catalog.services[id], service.driver == target.driver,
                  !target.isProtected || service.protected, service.node == devices[target.primaryDevice],
                  Set(service.members.keys) == Set(target.devices.compactMap { devices[$0] }) else {
                throw ValidationError("服务\(target.id)的本地类型、保护或参与节点与模板不一致")
            }
            desired[id] = target.state
        }
        let draft = ModeDraft(name:name,description:description,scope:devices.values.sorted(),desired:desired)
        _ = try draft.parameters(editing:nil,catalog:catalog)
        return draft
    }
}
